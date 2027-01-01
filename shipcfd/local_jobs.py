# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Single-writer local queue over prepared records, with an injected runner.

No default runner launches OpenFOAM. A native adapter must supply tested mesh
checks, process ownership and solver-completion evidence before it is enabled.
"""

from __future__ import annotations

import copy
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from shipcfd import animation_frames, native_worker
from shipcfd.clean_case import MESH_RECONSTRUCTION_RECORD
from shipcfd.domain import estimate_cell_count
from shipcfd.mesh_gate import MeshGateError, parse_checkmesh
from shipcfd.resource_policy import stage_resources
from shipcfd.resources import memory_failure
from shipcfd.native_worker import case_paths, mesh_inventory, solver_fields_inventory
from shipcfd.run_record import (
    QUICK_ESTIMATE,
    RunRecordError,
    _atomic_write,
    _json_bytes,
    _owned,
    _sha,
    load_run_record,
    solve_end,
)
from shipcfd.solve_resume import (
    checkpoint_matches,
    continuation_paths,
    inspect_checkpoint,
    prepare_continuation,
    verify_launch_inputs,
)


# How long an idle-only close waits for the queue's lock. It is well below the 2.5 s that Setup waits for the
# answer, so that the request is either answered or abandoned before Setup asks its next question.
CLOSE_IF_IDLE_WAIT = 1.0

class JobError(Exception):
    """An invalid job operation, conflict or damaged journal."""


class JobBusy(JobError):
    """Another writer/worker or an unresolved execution owns the queue."""


class JobStateChanged(JobError):
    """The job is no longer in the state the caller's decision was made for."""

    def __init__(self, status, *, replaced=False):
        super().__init__(f"job is {status.replace('_', ' ')}")
        self.status = status
        # True when the status is one the caller expected but the job has been
        # committed again since: a later request or attempt of the same job.
        self.replaced = replaced


class _ResourceBlocked(JobError):
    pass


class _NoSavedSolution(JobError):
    """Inspection finished without a structurally complete saved flow state."""

    def __init__(self, diagnostics):
        detail = "; ".join(
            f"{item['path']}: {item['reason']}" for item in diagnostics[:3]
        )
        super().__init__(
            "No complete saved solution was found. "
            + (detail or "No positive saved time with all required fields was found.")
        )


def _whole_intervals(remaining, interval):
    """Time to add to reach the original end, as a whole number of save intervals.

    OpenFOAM counts its saves from the time a run starts at (Time::operator++,
    adjustableRunTime), which for a continuation is the saved time it starts
    from. The solution at the new end is therefore saved only when the added
    time is a whole number of intervals. A solution saved by Stop lies between
    the scheduled saves; the suggestion is then the next whole number
    of intervals, which ends a little after the original end.
    """
    if not (remaining > 0 and interval > 0 and math.isfinite(remaining / interval)):
        return 0.0
    return float(f"{math.ceil(remaining / interval - 1e-9) * interval:.12g}")


class StopSignal(threading.Event):
    """A stop request; `now` adds that nothing is to be waited for.

    A Stop of a running solve lets the solver finish its time step and save it.
    `now` is set where that is not wanted: by Stop now, and when the service ends.
    """

    def __init__(self):
        super().__init__()
        self.now = threading.Event()


class _CancelledPreparation(Exception):
    """Our copy/hash stopped before launch, or after confirmed native exit."""


def _unstarted_continuation(state):
    """Recognize only a confirmed prelaunch stop with a saved continuation source."""
    if state["status"] != "finished" or not state.get("resume_source"):
        return False
    attempt = state.get("active_attempt")
    if attempt and state.get("outcome") in {"failed", "cancelled"} and (
        state.get("result") or {}
    ).get("resource_blocked_before_launch") is True:
        return True
    return state.get("outcome") == "cancelled" and (
        not attempt or state.get("cancelled_before_launch") == attempt
    )


@dataclasses.dataclass(frozen=True)
class StageContext:
    job_id: str
    phase: str
    attempt_dir: Path
    case_dir: Path
    input_record: Path
    mesh_attempt: int
    yplus_estimate: float
    end_time: float
    n_cores: int
    resume_time: float | None = None
    launch_request_sha256: str | None = None
    accepted_mesh_sha256: str | None = None
    resume_mesh_files: list | None = None
    resource_plan: dict | None = None


@dataclasses.dataclass(frozen=True)
class StageResult:
    returncode: int | None
    processes_stopped: bool = False
    mesh_checks_passed: bool | None = None
    normal_end_reached: bool | None = None
    detail: str = ""
    checkpoint: str = "unverified"
    retry_allowed: bool = True
    mesh_proof_sha256: str | None = None
    fields_proof_sha256: str | None = None
    # What the supervisor observed of a Stop that asked the solver to save;
    # the queue adds whether the saved time step was verified.
    save_on_stop: dict | None = None
    resource_blocked_before_launch: bool = False

    def __post_init__(self):
        if self.returncode is not None and type(self.returncode) is not int:
            raise ValueError("return code must be an integer or unknown")
        if type(self.processes_stopped) is not bool:
            raise ValueError("process termination must be explicitly confirmed")
        if type(self.retry_allowed) is not bool:
            raise ValueError("retry eligibility must be explicitly boolean")
        if type(self.resource_blocked_before_launch) is not bool or (
            self.resource_blocked_before_launch and
            (self.returncode != 125 or not self.processes_stopped or self.retry_allowed)
        ):
            raise ValueError("invalid prelaunch resource-block receipt")
        if self.mesh_proof_sha256 is not None and (
            not isinstance(self.mesh_proof_sha256, str)
            or len(self.mesh_proof_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.mesh_proof_sha256)
        ):
            raise ValueError("invalid initialized mesh proof checksum")
        if self.fields_proof_sha256 is not None and (
            not isinstance(self.fields_proof_sha256, str)
            or len(self.fields_proof_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.fields_proof_sha256)
        ):
            raise ValueError("invalid exit-time saved-field proof checksum")
        if self.save_on_stop is not None and not isinstance(self.save_on_stop, dict):
            raise ValueError("invalid save-on-stop record")
        if any(
            v is not None and type(v) is not bool
            for v in (self.mesh_checks_passed, self.normal_end_reached)
        ):
            raise ValueError("stage checks must be boolean or unknown")
        if not isinstance(self.detail, str) or self.checkpoint not in {
            "unverified",
            "available",
            "unavailable",
        }:
            raise ValueError("invalid termination diagnostics")


Runner = Callable[[StageContext, threading.Event], StageResult]


def _digest(value) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


class LocalJobs:
    """Own one project's queue; run_next may run in a service worker thread.

    stop() and read methods remain available during a runner call. close()
    requires that call to finish. Reopening uncertain work blocks new launches;
    it never assumes that a process disappeared with its service.
    """

    def __init__(self, project: Path, runner: Runner, *, runner_identity: str):
        if (
            not callable(runner)
            or not isinstance(runner_identity, str)
            or not runner_identity
        ):
            raise JobError("an identified runner is required")
        self.resource_provider = None
        self.automatic_resources = None
        self.root = Path(project).resolve()
        self.state_dir = _owned(self.root, "jobs")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.journal = self.state_dir / "journal.jsonl"
        self.runner, self.runner_identity = runner, runner_identity
        self._mutex = threading.RLock()
        self._jobs, self._keys, self._events = {}, {}, []
        # Journal sequence number of each job's latest committed state. The
        # journal is append-only, so the number only grows, also across
        # restarts, and identifies one state of one job.
        self._revisions = {}
        # Only a successfully hashed, stable tree is cached. This lives no
        # longer than our exclusive queue ownership and never survives reboot.
        self._field_verification_cache = {}
        self._active = None
        self._display_active = False
        self._cancel = StopSignal()
        self._shutdown_requested = threading.Event()
        self._closed = self._poisoned = False
        self._lock = (self.state_dir / "writer.lock").open("a+b")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock.close()
            raise JobBusy("another service owns this project queue") from exc
        try:
            self._read_journal()
            for state in list(self._jobs.values()):
                if state["status"] in {"running", "stop_requested"}:
                    recovered = copy.deepcopy(state)
                    recovered["status"] = "recovery_required"
                    self._commit(
                        recovered,
                        "service restarted; process ownership must be reconciled",
                    )
        except Exception:
            self._lock.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        with self._mutex:
            if self._active is not None:
                raise JobBusy("stop and reconcile the active operation before closing")
            if not self._closed:
                self._lock.close()
                self._closed = True

    def _ready(self):
        if self._closed or self._poisoned:
            raise JobError("queue is closed or requires recovery after a write failure")

    def _read_journal(self):
        raw = self.journal.read_bytes() if self.journal.exists() else b""
        if raw and not raw.endswith(b"\n"):
            end = raw.rfind(b"\n") + 1
            _atomic_write(
                self.state_dir / f"torn-tail-{uuid.uuid4().hex}.bin", raw[end:]
            )
            _atomic_write(self.journal, raw[:end])
            raw = raw[:end]
        for line in raw.splitlines():
            try:
                event = json.loads(line)
                digest = event.pop("digest")
                previous = self._events[-1]["digest"] if self._events else None
                if (
                    set(event)
                    != {"seq", "previous", "at", "state", "reason", "key", "payload"}
                    or event["seq"] != len(self._events) + 1
                    or event["previous"] != previous
                    or _digest(event) != digest
                ):
                    raise ValueError("event sequence/checksum mismatch")
                event["digest"] = digest
                self._apply(event)
            except (ValueError, TypeError, KeyError) as exc:
                raise JobError(f"damaged job journal: {exc}") from exc

    def _apply(self, event):
        state = event["state"]
        if not isinstance(state, dict) or not isinstance(state.get("job_id"), str):
            raise JobError("invalid job state")
        self._jobs[state["job_id"]] = state
        self._revisions[state["job_id"]] = event["seq"]
        if event["key"] is not None:
            old = self._keys.get(event["key"])
            value = (event["payload"], state["job_id"])
            if old is not None and old != value:
                raise JobError("conflicting durable request key")
            self._keys[event["key"]] = value
        self._events.append(event)

    def _commit(self, state, reason, *, key=None, payload=None):
        self._ready()
        event = {
            "seq": len(self._events) + 1,
            "previous": self._events[-1]["digest"] if self._events else None,
            "at": datetime.now(timezone.utc).isoformat(),
            "state": copy.deepcopy(state),
            "reason": reason,
            "key": key,
            "payload": _digest(payload) if key is not None else None,
        }
        event["digest"] = _digest(event)
        try:
            with self.journal.open("ab") as stream:
                stream.write(
                    json.dumps(event, allow_nan=False, sort_keys=True).encode() + b"\n"
                )
                stream.flush()
                os.fsync(stream.fileno())
            fd = os.open(self.state_dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except Exception:
            self._poisoned = True
            raise
        self._apply(event)

    def _repeated(self, key, payload):
        if not isinstance(key, str) or not key or len(key) > 200:
            raise JobError("a request key of 1-200 characters is required")
        old = self._keys.get(key)
        if old is None:
            return None
        if old[0] != _digest(payload):
            raise JobError("request key already used with a different payload")
        return copy.deepcopy(self._jobs[old[1]])

    def get(self, job_id):
        with self._mutex:
            self._ready()
            try:
                return copy.deepcopy(self._jobs[job_id])
            except KeyError as exc:
                raise JobError("unknown job") from exc

    def snapshot(self, *, revisions=False):
        """Read all current states without scheduling work or truncating events.

        With `revisions`, also return each job's revision, read under the same
        lock so that a revision always belongs to the state returned with it.
        """
        with self._mutex:
            self._ready()
            states = copy.deepcopy(list(self._jobs.values()))
            return (states, dict(self._revisions)) if revisions else states

    def revision(self, job_id):
        """Journal sequence number of the job's latest committed state."""
        with self._mutex:
            self._ready()
            try:
                return self._revisions[job_id]
            except KeyError as exc:
                raise JobError("unknown job") from exc

    @contextmanager
    def case_change_guard(self, run_ids, *, record_paths=None):
        """Hold scheduling while a stopped logical case changes catalogue.

        A logical case can contain several immutable execution versions. An
        active, queued, unreconciled or unknown version blocks the entire case.
        No files are removed, including meshes used by another logical case.
        """
        with self._mutex:
            self._ready()
            run_ids = set(run_ids)
            for run_id in run_ids:
                state = self._jobs.get(run_id)
                if state is None:
                    record = (record_paths or {}).get(run_id)
                    if record is not None and any(
                        (record.parent / phase).exists() for phase in ("mesh", "solve")
                    ):
                        raise JobError(
                            "Untracked execution files exist for this case; recover its job history before changing it"
                        )
                    continue  # A preparation without execution files never launched.
                if (
                    self._active == run_id
                    or state["status"] not in {"waiting", "paused", "finished"}
                    or (
                        state.get("active_attempt")
                        and (state.get("result") or {}).get("processes_stopped")
                        is not True
                    )
                ):
                    raise JobError(
                        "Stop or recover every active version of this case before changing it"
                    )
            yield

    def activity(self):
        """What is running now: "idle", "mesh" or "solve". For Setup's question before it closes the application.

        No lock and no disk: like the health check, this must answer while a copy or an inventory holds the queue.
        """
        active = self._active
        if active is not None:
            return "solve" if (self._jobs.get(active) or {}).get("phase") == "solve" else "mesh"
        # a queued job is work too: the worker starts it within a quarter of a second
        for state in list(self._jobs.values()):
            if state.get("status") == "queued":
                return "solve" if state.get("phase") == "solve" else "mesh"
        return "idle"

    def close_if_idle(self, closing):
        """Set ``closing`` only if nothing is running or queued, under the lock that launches a queued job.

        Setup's consent to close an idle application must not stop work that began while its question was open.
        True: closing. False: work is running or queued. None: the queue is busy and could not be asked.
        """
        # A case change can hold the lock for longer than Setup waits for an answer. The request then answers
        # "busy" at once and leaves nothing pending: a close must never take effect after its question was
        # answered again.
        if not self._mutex.acquire(timeout=CLOSE_IF_IDLE_WAIT):
            return None
        try:
            if self._active is not None or any(s["status"] == "queued" for s in self._jobs.values()):
                return False
            closing.set()
            return True
        finally:
            self._mutex.release()

    def cancel_active(self):
        """Trusted shutdown fallback even if durable state cannot be written.

        This only signals cancellation. Reopening the existing launch intent
        still requires reconciliation; it never records a successful stop.
        """
        # Never wait behind a case inventory/copy to request cancellation.
        self._shutdown_requested.set()
        # The service is ending: a solver is not waited for while it saves.
        self._cancel.now.set()
        self._cancel.set()

    def _check_copy_cancel(self):
        if self._shutdown_requested.is_set() or (
            self._active is not None and self._cancel.is_set()
        ):
            raise _CancelledPreparation

    def _case_inventory(self, root, paths, *, stopped=False, verify_check=None):
        def check():
            if verify_check:
                verify_check()
            if stopped:
                if self._shutdown_requested.is_set():
                    raise _CancelledPreparation
            else:
                self._check_copy_cancel()

        records = []
        for path in sorted(set(paths)):
            check()
            relative = path.relative_to(root).as_posix()
            checked = _owned(root, relative)
            digest = hashlib.sha256()
            with checked.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    check()
                    digest.update(chunk)
            records.append(
                {
                    "path": relative,
                    "sha256": digest.hexdigest(),
                    "size": checked.stat().st_size,
                }
            )
        return records

    def _copy_case(self, source, target):
        self._check_copy_cancel()
        with open(source, "rb") as incoming, open(target, "xb") as outgoing:
            while chunk := incoming.read(1024 * 1024):
                self._check_copy_cancel()
                outgoing.write(chunk)
        shutil.copystat(source, target)
        return target

    def pause_pending(self):
        """Service restart/close never implicitly restarts pending native work."""
        with self._mutex:
            for original in list(self._jobs.values()):
                if original["status"] == "queued":
                    state = copy.deepcopy(original)
                    state["status"] = "paused"
                    self._commit(state, "paused; explicit resume required")

    def resume(self, job_id, *, expected_sha256, key):
        with self._mutex:
            payload = {"op": "resume", "job_id": job_id, "sha256": expected_sha256}
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            state = self.get(job_id)
            # A continuation stopped or blocked before its solver started keeps its
            # verified saved solution, so it resumes like one paused when the
            # application closed; otherwise only a fresh solve was left.
            unstarted = _unstarted_continuation(state)
            if state["input_sha256"] != expected_sha256 or not (
                state["status"] == "paused" or unstarted
            ):
                raise JobError(
                    "Only a saved paused job, or an unstarted continuation, "
                    "with matching inputs can resume"
                )
            record = self._verify_record(state)
            if state["phase"] == "solve":
                self._verify_mesh(state)
                if unstarted:
                    self._verify_resume_source(state, state["resume_source"], record)
            state["status"] = "queued"
            if unstarted:
                state["outcome"] = None
                # The unstarted attempt and its receipt stay on disk and in the journal.
                state["active_attempt"] = None
                state.pop("cancelled_before_launch", None)
                state.pop("result", None)
            self._commit(state, "explicitly resumed", key=key, payload=payload)
            return self.get(job_id)

    def retry(self, job_id, *, expected_sha256, key, automatic=False):
        """Keep all previous attempts; restart a stage, never an unverified timestep."""
        with self._mutex:
            payload = {"op": "retry_automatic" if automatic else "retry", "job_id": job_id, "sha256": expected_sha256}
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            state = self.get(job_id)
            if (
                state["input_sha256"] != expected_sha256
                or state["status"] != "finished"
            ):
                raise JobError("Only a stopped job with matching inputs can be retried")
            # A continuation is frozen with the controls of its saved time; a
            # solve from 0 s needs settings of its own, saved as a new version
            # A retry would launch it with the controls of the mesh it
            # was continued from, which the preflight refuses.
            if state.get("continued_from"):
                raise JobError(
                    "This case version continues a saved solution, so it cannot be started again "
                    "from 0 s. Save solve settings for a solve from 0 s in Solver settings, then "
                    "start that solve."
                )
            self._verify_record(state)
            if automatic:
                if not self.resource_provider or state["outcome"] != "failed":
                    raise JobError("Automatic recovery needs a failed local stage.")
                state["automatic_retry"] = True
            if state["accepted_mesh"]:
                self._verify_mesh(state)
                state["phase"], state["status"] = "solve", "waiting"
            else:
                state["phase"], state["status"], state["mesh_attempts"] = (
                    "mesh",
                    "paused",
                    0,
                )
            if automatic:
                state["status"] = "queued"
            state["outcome"] = None
            state.pop("resume_source", None)
            state.pop("resume_candidate", None)
            self._commit(
                state,
                "new stage attempt requested; previous outputs retained",
                key=key,
                payload=payload,
            )
            return self.get(job_id)

    def continue_solve(self, job_id, *, expected_sha256, key):
        """Continue an inspected saved write in a new immutable-lineage segment."""
        with self._mutex:
            payload = {
                "op": "continue_solve",
                "job_id": job_id,
                "sha256": expected_sha256,
            }
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            state = self.get(job_id)
            if state.get("method") == QUICK_ESTIMATE:
                raise JobError("A Quick estimate is not continued; solve it again")
            if (
                state["input_sha256"] != expected_sha256
                or state["status"] != "finished"
                or state["phase"] != "solve"
                or state["outcome"] == "completed"
            ):
                raise JobError(
                    "Continue requires a stopped, incomplete solve with unchanged inputs"
                )
            candidate = state.get("resume_candidate")
            record = self._verify_record(state)
            self._verify_mesh(state)
            if (
                not candidate
                and (state.get("result") or {}).get("checkpoint") == "unverified"
            ):
                # A quick application close may interrupt checkpoint hashing
                # after native exit. The explicit Continue action completes it.
                self._record_checkpoint(
                    state,
                    record,
                    (state.get("result") or {}).get("mesh_proof_sha256"),
                    (state.get("result") or {}).get("fields_proof_sha256"),
                )
                candidate = state.get("resume_candidate")
            if not candidate:
                raise JobError(
                    "No verified complete saved write is available; restart the solve from the accepted mesh"
                )
            self._verify_resume_source(state, candidate, record)
            state.update(
                status="queued",
                outcome=None,
                until="solve",
                resume_source=copy.deepcopy(candidate),
            )
            self._commit(
                state,
                "continue from verified saved write in a new solve segment",
                key=key,
                payload=payload,
            )
            return self.get(job_id)

    def _verify_resume_source(self, state, source, record, *, deadline=None):
        deadline = deadline if deadline is not None else time.monotonic() + 150

        def check():
            if time.monotonic() >= deadline:
                raise JobError(
                    "Saved-checkpoint verification exceeded its 150-second interactive budget; storage throughput or saved-history size prevents interactive verification"
                )

        attempt = _owned(self.root, source["attempt"])
        source_record = (
            load_run_record(_owned(self.root, source["source_record"]))
            if source.get("source_record")
            else record
        )
        source_input = source.get("source_input_sha256", state["input_sha256"])
        if _sha(source_record.path) != source_input:
            raise JobError("Continuation source input record changed")
        if attempt.parent != source_record.path.parent / "solve":
            raise JobError("Continuation source does not belong to this run")
        if source["accepted_mesh_sha256"] != _digest(state["accepted_mesh"]):
            raise JobError("Continuation accepted mesh differs")
        request_path = attempt / "request.json"
        if _sha(request_path) != source["request_sha256"]:
            raise JobError("Continuation source request changed")
        request = json.loads(request_path.read_text())
        if (
            request.get("input_sha256") != source_input
            or request.get("accepted_mesh_sha256") != source["accepted_mesh_sha256"]
        ):
            raise JobError(
                "Continuation source is not bound to these frozen inputs and mesh"
            )
        case = attempt / "case"
        self._verify_initialized_mesh(
            state, attempt, request, source["mesh_proof_sha256"], check
        )
        if source.get("recovery_proof_sha256"):
            self._verify_recovered_fields(state, attempt, request, source, check)
        else:
            self._verify_solver_fields(
                state,
                attempt,
                request,
                source["mesh_proof_sha256"],
                source.get("fields_proof_sha256"),
                check,
            )
        if any(p.is_symlink() for p in case_paths(case)):
            raise JobError("Linked solve outputs cannot be continued")
        if (
            self._case_inventory(
                self.root,
                continuation_paths(case, source["checkpoint"])
                if source.get("copy_scope") == "checkpoint-and-histories/1"
                else (p for p in case.rglob("*") if p.is_file()),
                verify_check=check,
            )
            != source["files"]
        ):
            raise JobError("Saved solve output changed after checkpoint verification")
        current = inspect_checkpoint(case, request.get("resource_plan", {}).get("workers", record.spec.n_cores), check)
        if not checkpoint_matches(source["checkpoint"], current):
            raise JobError("Saved checkpoint changed")
        # This changes only derived parser metadata. Anchored launch/mesh/field
        # bytes and complete copy inventory were verified above and are never
        # re-sealed to conceal a mismatch. Paused legacy continuations can also
        # use their checked fields without reinitialising them.
        source["checkpoint"] = current
        return case

    def _verify_initialized_mesh(
        self, state, attempt, request, proof_sha256, check=None
    ):
        proof_path = attempt / "native-mesh.json"
        if (
            not proof_sha256
            or not proof_path.is_file()
            or _sha(proof_path) != proof_sha256
        ):
            raise JobError(
                "Initialized mesh identity was not retained by the solver run; continuation is unavailable"
            )
        proof = json.loads(proof_path.read_text())
        if (
            proof.get("schema") != "shipcfd.initialized-mesh/1"
            or proof.get("accepted_mesh_sha256") != _digest(state["accepted_mesh"])
            or proof.get("input_request_sha256") != _sha(attempt / "request.json")
        ):
            raise JobError(
                "Initialized mesh proof does not match the accepted mesh and launch inputs"
            )
        expected_mesh_inputs = [
            {**f, "path": f["path"].removeprefix("case/")}
            for f in request["case_files"]
            if "polyMesh" in Path(f["path"]).parts
        ]
        if proof.get("input_mesh_files") != expected_mesh_inputs:
            raise JobError(
                "Initialized mesh proof lacks verification of its launch mesh"
            )
        verify_launch_inputs(attempt / "case", request, check)
        if mesh_inventory(attempt / "case", check) != proof.get("files"):
            raise JobError(
                "Mesh changed after the solver run was initialized; continuation is unavailable"
            )
        return proof

    def _verify_solver_fields(
        self, state, attempt, request, mesh_sha256, fields_sha256, check=None
    ):
        path = _owned(attempt, "native-fields.json")
        if not fields_sha256 or not path.is_file() or _sha(path) != fields_sha256:
            raise JobError(
                "Exit-time saved-field proof is missing or changed; continuation is unavailable"
            )
        proof = json.loads(path.read_text())
        native_request_path = _owned(attempt, "native-request.json")
        owner_path = _owned(attempt, "native-owner.json")
        native_request = json.loads(native_request_path.read_text())
        owner = json.loads(owner_path.read_text())
        receipt = json.loads(_owned(attempt, "native-mesh-receipt.json").read_text())
        if not all(
            isinstance(value, dict) for value in (proof, native_request, owner, receipt)
        ):
            raise JobError("Malformed exit-time saved-field or guardian proof")
        if (
            proof.get("schema") != "shipcfd.solver-fields/1"
            or receipt.get("schema") != "shipcfd.initialized-mesh-receipt/1"
            or any(
                receipt.get(key) != proof.get(key)
                for key in (
                    "input_request_sha256",
                    "accepted_mesh_sha256",
                    "mesh_proof_sha256",
                    "guardian_sha256",
                    "native_request_sha256",
                    "owner_sha256",
                )
            )
            or proof.get("processes_stopped") is not True
            or proof.get("input_request_sha256") != _sha(attempt / "request.json")
            or proof.get("accepted_mesh_sha256") != _digest(state["accepted_mesh"])
            or proof.get("mesh_proof_sha256") != mesh_sha256
            or proof.get("guardian_sha256") != request.get("guardian_sha256")
            or not request.get("guardian_sha256")
            or proof.get("native_request_sha256") != _sha(native_request_path)
            or proof.get("owner_sha256") != _sha(owner_path)
            or native_request.get("case") != str(attempt / "case")
            or type(native_request.get("parent_pid")) is not int
            or native_request["parent_pid"] <= 0
            or owner.get("parent_pid") != native_request["parent_pid"]
            or type(owner.get("parent_pid")) is not int
            or owner.get("subreaper") is not True
            or type(owner.get("pid")) is not int
            or owner["pid"] <= 0
            or type(owner.get("start_ticks")) is not int
            or owner["start_ticks"] <= 0
            or not isinstance(owner.get("boot_id"), str)
            or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                owner["boot_id"],
            )
        ):
            raise JobError(
                "Exit-time saved-field proof does not match its frozen launch and guardian"
            )
        identity = solver_fields_inventory(attempt / "case", check, stat_only=True)
        cache_key = (str(attempt), fields_sha256)
        if self._field_verification_cache.get(cache_key) != identity:
            if solver_fields_inventory(attempt / "case", check) != proof.get("entries"):
                raise JobError("Saved fields changed after the solver exited")
            if (
                solver_fields_inventory(attempt / "case", check, stat_only=True)
                != identity
            ):
                raise JobError("Saved fields changed during field verification")
            self._field_verification_cache[cache_key] = identity
        return proof

    def _verify_recovered_fields(self, state, attempt, request, source, check=None):
        """Check a post-interruption snapshot without calling it an exit proof."""
        path = _owned(attempt, source["recovery_proof_path"])
        if not path.is_file() or _sha(path) != source.get("recovery_proof_sha256"):
            raise JobError("Recovered saved-field proof is missing or changed")
        proof = json.loads(path.read_text())
        owner_path = _owned(attempt, "native-owner.json")
        owner = json.loads(owner_path.read_text())
        native_request = _owned(attempt, "native-request.json")
        receipt = json.loads(_owned(attempt, "native-mesh-receipt.json").read_text())
        absence = proof.get("absence") if isinstance(proof, dict) else None
        if (
            not isinstance(proof, dict)
            or not isinstance(receipt, dict)
            or not isinstance(owner, dict)
            or not isinstance(absence, dict)
            or proof.get("schema") != "shipcfd.recovered-solver-fields/1"
            or proof.get("proof_kind")
            not in {"recovered_after_process_absence", "legacy_reverified"}
            or absence.get("schema") != "shipcfd.process-absence/1"
            or absence.get("former_execution_absent") is not True
            or absence.get("method")
            not in {
                "boot_changed",
                "dedicated_account_scan",
                "recorded_guarded_termination",
            }
            or absence.get("owner_sha256") != _sha(owner_path)
            or absence.get("previous_boot_id") != owner.get("boot_id")
            or not isinstance(absence.get("observed_boot_id"), str)
            or not re.fullmatch(r"[0-9a-f-]{36}", absence["observed_boot_id"])
            or (
                absence["method"] == "boot_changed"
                and absence["previous_boot_id"] == absence["observed_boot_id"]
            )
            or (
                absence["method"] == "dedicated_account_scan"
                and absence["previous_boot_id"] != absence["observed_boot_id"]
            )
            or absence.get("workspace_writer_lock_held") is not True
            or type(owner.get("pid")) is not int
            or owner["pid"] <= 0
            or type(owner.get("start_ticks")) is not int
            or owner["start_ticks"] <= 0
            or owner.get("subreaper") is not True
            or any(
                proof.get(key) != receipt.get(key)
                for key in (
                    "input_request_sha256",
                    "accepted_mesh_sha256",
                    "mesh_proof_sha256",
                    "guardian_sha256",
                    "native_request_sha256",
                    "owner_sha256",
                )
            )
            or proof.get("input_request_sha256") != _sha(attempt / "request.json")
            or proof.get("accepted_mesh_sha256") != _digest(state["accepted_mesh"])
            or proof.get("guardian_sha256") != request.get("guardian_sha256")
            or proof.get("native_request_sha256") != _sha(native_request)
            or proof.get("owner_sha256") != _sha(owner_path)
        ):
            raise JobError(
                "Recovered saved fields are not bound to the frozen launch and process-absence evidence"
            )
        if absence["method"] == "recorded_guarded_termination":
            result_path = _owned(attempt, "native-result.json")
            result = json.loads(result_path.read_text())
            if (
                absence.get("native_result_sha256") != _sha(result_path)
                or not isinstance(result, dict)
                or result.get("processes_stopped") is not True
                or result.get("mesh_proof_sha256") != proof.get("mesh_proof_sha256")
            ):
                raise JobError("The recorded guardian termination receipt changed")
        selected = None
        if proof.get("scope") == "selected-checkpoint/1":
            checkpoint = proof["checkpoint"]
            selected = {
                (f"processor{i}/" if checkpoint["n_cores"] > 1 else "") + name
                for i, name in enumerate(checkpoint["time_names"])
            }
        if solver_fields_inventory(
            attempt / "case", check, selected_paths=selected
        ) != proof.get("entries"):
            raise JobError("Saved fields changed after interrupted-run verification")
        return proof

    def _recover_saved_fields(
        self,
        state,
        record,
        mesh_sha256,
        absence,
        *,
        proof_kind="recovered_after_process_absence",
        deadline=None,
    ):
        """Capture only after trusted runtime absence proof, never after hash failure."""
        if (
            not isinstance(absence, dict)
            or absence.get("former_execution_absent") is not True
        ):
            raise JobError(
                "A runtime process-absence receipt is required for crash checkpoint recovery"
            )
        attempt = _owned(self.root, state["active_attempt"])
        request = json.loads(_owned(attempt, "request.json").read_text())
        deadline = deadline if deadline is not None else time.monotonic() + 150

        def check():
            if self._shutdown_requested.is_set():
                raise JobError("Service closing during recovery verification")
            if time.monotonic() >= deadline:
                raise JobError(
                    "Selected-checkpoint verification exceeded its 150-second cooperative limit; storage throughput or checkpoint size prevents interactive verification"
                )

        self._verify_initialized_mesh(state, attempt, request, mesh_sha256, check)
        diagnostics = []
        checkpoint = inspect_checkpoint(attempt / "case", request.get("resource_plan", {}).get("workers", record.spec.n_cores), check, diagnostics=diagnostics)
        if checkpoint is None:
            raise _NoSavedSolution(diagnostics)
        receipt = json.loads(_owned(attempt, "native-mesh-receipt.json").read_text())
        selected = {
            (f"processor{i}/" if checkpoint["n_cores"] > 1 else "") + name
            for i, name in enumerate(checkpoint["time_names"])
        }
        proof = {
            **{
                key: receipt.get(key)
                for key in (
                    "input_request_sha256",
                    "accepted_mesh_sha256",
                    "mesh_proof_sha256",
                    "guardian_sha256",
                    "native_request_sha256",
                    "owner_sha256",
                )
            },
            "schema": "shipcfd.recovered-solver-fields/1",
            "proof_kind": proof_kind,
            "scope": "selected-checkpoint/1",
            "absence": copy.deepcopy(absence),
            "checkpoint": checkpoint,
            "entries": solver_fields_inventory(
                attempt / "case", check, selected_paths=selected
            ),
            "verified_utc": datetime.now(timezone.utc).isoformat(),
            "limitation": (
                "Legacy structural readability and current bytes checked; byte identity before this check is unverified"
                if proof_kind == "legacy_reverified"
                else "Structural readability and current bytes checked after interruption; pre-crash completion and pre-crash byte identity are unverified"
            ),
        }
        name = "recovery-fields-" + uuid.uuid4().hex + ".json"
        path = attempt / name
        _atomic_write(path, _json_bytes(proof))
        source = {"recovery_proof_path": name, "recovery_proof_sha256": _sha(path)}
        self._verify_recovered_fields(state, attempt, request, source, check)
        return source

    def _record_checkpoint(
        self,
        state,
        record,
        proof_sha256=None,
        fields_sha256=None,
        *,
        recovery=None,
        deadline=None,
    ):
        """Seal stopped outputs once, not on every GUI poll. No original edits."""
        state.pop("resume_candidate", None)
        if state["phase"] != "solve" or not state.get("accepted_mesh"):
            return "unavailable"
        attempt = _owned(self.root, state["active_attempt"])
        request_path = attempt / "request.json"
        if not request_path.is_file():
            return "unavailable"
        request = json.loads(request_path.read_text())
        mesh_hash = _digest(state["accepted_mesh"])
        if (
            request.get("accepted_mesh_sha256") != mesh_hash
            or request.get("input_sha256") != state["input_sha256"]
        ):
            return (
                "unavailable"  # Old attempts without frozen lineage cannot be resumed.
            )
        deadline = deadline if deadline is not None else time.monotonic() + 150

        def check_shutdown():
            if self._shutdown_requested.is_set():
                raise _CancelledPreparation
            if time.monotonic() >= deadline:
                raise JobError(
                    "Saved-write verification exceeded its 150-second cooperative limit; storage throughput or saved-history size prevents interactive verification; existing exit proofs still require a full first hash"
                )

        try:
            proof = self._verify_initialized_mesh(
                state, attempt, request, proof_sha256, check_shutdown
            )
            if recovery:
                recovered_proof = self._verify_recovered_fields(
                    state, attempt, request, recovery, check_shutdown
                )
            else:
                self._verify_solver_fields(
                    state, attempt, request, proof_sha256, fields_sha256, check_shutdown
                )
            diagnostics = []
            checkpoint = inspect_checkpoint(
                attempt / "case", request.get("resource_plan", {}).get("workers", record.spec.n_cores), check_shutdown,
                diagnostics=diagnostics,
            )
            if checkpoint is None:
                raise _NoSavedSolution(diagnostics)
        except _CancelledPreparation:
            return "unverified"
        try:
            files = self._case_inventory(
                self.root,
                continuation_paths(attempt / "case", checkpoint),
                stopped=True,
                verify_check=check_shutdown,
            )
        except _CancelledPreparation:
            return (
                "unverified"  # Explicit Continue can finish verification after reopen.
            )
        state["resume_candidate"] = {
            "attempt": state["active_attempt"],
            "checkpoint": checkpoint,
            "accepted_mesh_sha256": mesh_hash,
            "request_sha256": _sha(request_path),
            "files": files,
            "mesh_proof_sha256": proof_sha256,
            "fields_proof_sha256": fields_sha256,
            "mesh_files": proof["files"],
            "source_record": state["record"],
            "source_input_sha256": state["input_sha256"],
            "source_job_id": state["job_id"],
            "copy_scope": "checkpoint-and-histories/1",
            "proof_kind": (
                recovered_proof["proof_kind"] if recovery else "guarded_exit"
            ),
            **(
                {
                    "recovery_proof_sha256": recovery["recovery_proof_sha256"],
                    "recovery_proof_path": recovery["recovery_proof_path"],
                }
                if recovery
                else {}
            ),
        }
        return "available"

    @staticmethod
    def _stop_save_outcome(state, result):
        """Say that a Stop saved the solver's time step only where that is proven.

        The solver ending after the request proves nothing: it may have ended for
        another reason, or the request may not have been read. The time step
        counts as saved only when the name of the last time in the solver's log
        is, as text, the name of the newest complete saved time that this queue
        has just verified for the attempt, in every rank, and the attempt's
        controls were put back. The solver gives a time step one name, in its
        log and for its directory; a numerical tolerance would call a
        neighbouring step the same one.
        """
        observed = result.save_on_stop
        if state.get("method") == QUICK_ESTIMATE:
            # Nothing is continued from a stopped Quick estimate, so no save is looked for.
            if not result.detail.startswith("stop requested"):
                return result
            last = observed.get("final_time_name") if isinstance(observed, dict) else None
            reached = (f"at iteration {last}" if isinstance(last, str) and re.fullmatch(r"[0-9]{1,9}", last)
                       else "before its last iteration")
            return dataclasses.replace(result, detail=(
                f"stop requested; the solver ended {reached}. A Quick estimate gives a result only "
                "when it reaches its last iteration"))
        if not isinstance(observed, dict) or observed.get("status") != "solver_ended":
            return result

        def time_name(value):
            return (
                value
                if isinstance(value, str) and re.fullmatch(r"[0-9.eE+-]{1,40}", value)
                else None
            )

        final = time_name(observed.get("final_time_name"))
        candidate = state.get("resume_candidate") or {}
        names = (
            (candidate.get("checkpoint") or {}).get("time_names")
            if result.checkpoint == "available"
            and candidate.get("attempt") == state.get("active_attempt")
            else None
        )
        saved = (
            names[0]
            if isinstance(names, list)
            and names
            and time_name(names[0])
            and all(name == names[0] for name in names)
            else None
        )
        restored = observed.get("controls_restored") is True
        matches = final is not None and saved is not None and saved == final
        verified = matches and restored
        if verified:
            statement = (
                "stop requested; the solver finished its time step, saved it and ended; "
                f"the saved time {saved} s was verified"
            )
        else:
            reason = (
                "the solver's log names no time step"
                if final is None
                else f"the log ends at {final} s and no complete saved time was verified"
                if saved is None
                else f"the log ends at {final} s; the latest complete saved time is {saved} s"
                if not matches
                else f"the time {saved} s is saved, but the solver controls of this attempt could not be put back"
            )
            statement = f"stop requested; the save of the last time step is not confirmed: {reason}"
        prefix = "stop requested; checkpoint not verified"
        # The supervisor's own note on the controls is said once, in the statement.
        rest = result.detail.replace(
            "; the solver controls of this attempt could not be put back", "", 1
        )
        detail = (
            statement + rest[len(prefix):]
            if rest.startswith(prefix)
            else f"{statement}; {rest}"
        )
        return dataclasses.replace(
            result,
            detail=detail,
            save_on_stop={**observed, "verified": verified, "saved_time_name": saved},
        )

    def _observed_solver_time(self, state):
        """Bounded log reading is informational; it never authorizes a restart."""
        observed = None
        if not state.get("active_attempt"):
            return observed
        try:
            log = _owned(self.root, state["active_attempt"] + "/case/log.interFoam")
            if not log.is_file() or log.is_symlink():
                return observed
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 262144))
                for line in stream.read().decode(errors="replace").splitlines():
                    match = re.fullmatch(r"Time\s*=\s*([-+0-9.eE]+)\s*", line.strip())
                    if match:
                        try:
                            value = float(match[1])
                        except ValueError:
                            continue
                        if math.isfinite(value) and value >= 0:
                            observed = value
        except (OSError, ValueError, RunRecordError):
            pass  # A missing progress log must not hide usable saved fields.
        return observed

    def continuation_preview(self, job_id, *, expected_sha256, absence_evidence=None):
        """Explicit inspection; never queues work or changes any source file."""
        with self._mutex:
            state = self.get(job_id)
            if state["input_sha256"] != expected_sha256:
                raise JobError("Stale source run checksum")
            if state.get("method") == QUICK_ESTIMATE:
                raise JobError("A Quick estimate is not continued; solve it again")
            record = self._verify_record(state)
            observed_time = self._observed_solver_time(state)
            times = {
                "original_end_time_s": record.spec.end_time,
                "observed_solver_time_s": observed_time,
                "write_interval_s": record.spec.write_interval,
            }
            deadline = time.monotonic() + 150

            def check_budget():
                if time.monotonic() >= deadline:
                    raise JobError(
                        "Saved-write verification exceeded its 150-second interactive budget; storage throughput or saved-history size prevents interactive verification"
                    )

            if state["status"] == "recovery_required":
                return {
                    **times,
                    "can_continue": False,
                    "reason": "Verify that the interrupted execution has stopped before inspecting saved writes",
                    "next_action": "recover",
                }
            if state["status"] != "finished" or self._active == job_id:
                return {
                    **times,
                    "can_continue": False,
                    "reason": "Stop the selected solve before inspecting saved writes",
                    "next_action": "wait",
                }
            if (
                state["phase"] != "solve"
                or not state.get("accepted_mesh")
                or not state.get("active_attempt")
            ):
                return {
                    **times,
                    "can_continue": False,
                    "reason_code": "no_saved_solution",
                    "reason": "This case has no saved flow solution to continue. Start a new solution from 0 s.",
                    "next_action": "fresh_solve",
                }
            if (state.get("result") or {}).get("processes_stopped") is not True:
                return {
                    **times,
                    "can_continue": False,
                    "reason": "Process termination has not been reconciled",
                    "next_action": "recover",
                }
            checking_accepted_mesh = True
            try:
                self._verify_mesh(state, check=check_budget)
                checking_accepted_mesh = False
                candidate = state.get("resume_candidate")
                if candidate:
                    previous_checkpoint = copy.deepcopy(candidate["checkpoint"])
                    self._verify_resume_source(
                        state, candidate, record, deadline=deadline
                    )
                    if candidate["checkpoint"] != previous_checkpoint:
                        self._commit(
                            state,
                            "explicit saved-write inspection upgraded derived field dimension metadata; byte proofs unchanged",
                        )
                else:
                    result = state.get("result") or {}
                    mesh_sha = result.get("mesh_proof_sha256")
                    fields_sha = result.get("fields_proof_sha256")
                    attempt = _owned(self.root, state["active_attempt"])
                    native_result_path = _owned(attempt, "native-result.json")
                    native_result = (
                        json.loads(native_result_path.read_text())
                        if native_result_path.exists()
                        else None
                    )
                    # Legacy completed runs predate the guardian's field seal.
                    # A present anchored digest remains authoritative, even if
                    # the journal predates that field. Never reseal a mismatch.
                    if fields_sha is None and isinstance(native_result, dict):
                        fields_sha = native_result.get("fields_proof_sha256")
                    # A journal can lack this digest even when the guardian
                    # retained both mesh and field records. Recover a missing
                    # reference before either field-verification path. Never
                    # replace a present digest, including a mismatched one.
                    if mesh_sha is None:
                        mesh_sha = self._recover_mesh_receipt(state, check_budget)
                    if mesh_sha is None:
                        return {
                            **times,
                            "can_continue": False,
                            "reason_code": "missing_mesh_record",
                            "reason": "This older run is missing the record needed to match its saved flow data to its mesh. It cannot be continued safely. Start a new solution from 0 s; existing results will be kept.",
                            "next_action": "fresh_solve",
                        }
                    if (
                        fields_sha is None
                        and not state.get("recovery_checkpoint")
                        and not (attempt / "native-fields.json").exists()
                    ):
                        absence = absence_evidence
                        if (
                            isinstance(native_result, dict)
                            and native_result.get("processes_stopped") is True
                            and native_result.get("mesh_proof_sha256") == mesh_sha
                        ):
                            owner_path = _owned(attempt, "native-owner.json")
                            owner = json.loads(owner_path.read_text())
                            absence = {
                                "schema": "shipcfd.process-absence/1",
                                "former_execution_absent": True,
                                "method": "recorded_guarded_termination",
                                "previous_boot_id": owner.get("boot_id"),
                                "observed_boot_id": Path(
                                    "/proc/sys/kernel/random/boot_id"
                                )
                                .read_text()
                                .strip(),
                                "owner_sha256": _sha(owner_path),
                                "workspace_writer_lock_held": True,
                                "native_result_sha256": _sha(native_result_path),
                            }
                        if absence is None:
                            return {
                                **times,
                                "can_continue": False,
                                "reason": "The old run has no exit-time field fingerprint; establish former-execution absence before verifying its current saved fields",
                                "next_action": "verify_process_absence",
                            }
                        state["recovery_checkpoint"] = self._recover_saved_fields(
                            state,
                            record,
                            mesh_sha,
                            absence,
                            proof_kind=(
                                "recovered_after_process_absence"
                                if isinstance(native_result, dict) and native_result.get("cancelled") is True
                                else "legacy_reverified"
                            ),
                            deadline=deadline,
                        )
                    self._record_checkpoint(
                        state,
                        record,
                        mesh_sha,
                        fields_sha,
                        recovery=state.get("recovery_checkpoint"),
                        deadline=deadline,
                    )
                    candidate = state.get("resume_candidate")
                    self._commit(
                        state, "explicit saved-write inspection; no solver queued"
                    )
                if not candidate:
                    return {
                        **times,
                        "can_continue": False,
                        "reason_code": "missing_launch_record",
                        "reason": "This older run is missing the original solver settings needed to check its saved solution. Start a new solution from 0 s; existing results will be kept.",
                        "next_action": "fresh_solve",
                    }
            except (OSError, ValueError, JobError) as exc:
                pending = isinstance(exc, TimeoutError) or any(
                    word in str(exc).lower()
                    for word in ("budget", "time limit", "cooperative limit")
                )
                no_solution = isinstance(exc, _NoSavedSolution)
                invalid_mesh = checking_accepted_mesh and isinstance(
                    exc, (JobError, ValueError, FileNotFoundError)
                )
                if pending:
                    code, action = "verification_timeout", "retry"
                    reason = "Checking the saved solution took longer than the allowed time. This does not mean the solution is missing. Retry the check; the solver remains stopped."
                elif invalid_mesh:
                    code, action = "accepted_mesh_changed", "new_mesh"
                    reason = "The saved accepted mesh is missing or has changed. It cannot be reused for a new or continued solution. Prepare a new Fine or Extra fine mesh, then start from 0 s. Existing results will be kept."
                elif no_solution:
                    code, action = "no_saved_solution", "fresh_solve"
                    reason = "No saved solution contains all the required flow data. Start a new solution from 0 s; existing results will be kept."
                elif isinstance(exc, OSError):
                    code, action = "saved_data_unreadable", "review_saved_files"
                    reason = "Some saved files could not be read. Review the details below and check that the case folder is accessible before trying again."
                else:
                    code, action = "saved_data_mismatch", "review_saved_files"
                    reason = "Saved data are missing, changed, or do not match the original mesh and solver settings. Continuation is blocked. Review the details below, or start a new solution from 0 s."
                return {
                    **times,
                    "can_continue": False,
                    "reason_code": code,
                    "reason": reason,
                    "technical_detail": str(exc),
                    "next_action": action,
                    "verification_pending": pending,
                }
            checkpoint = candidate["checkpoint"]
            progress_time = max(checkpoint["time"], observed_time or 0)
            rollback = bool(checkpoint["quarantine"]) or progress_time > checkpoint[
                "time"
            ] + max(1e-12, abs(checkpoint["time"]) * 5e-7)
            return {
                "can_continue": True,
                "run_id": job_id,
                "input_sha256": state["input_sha256"],
                "checkpoint_time_s": checkpoint["time"],
                "checkpoint_sha256": _digest(candidate),
                "original_end_time_s": record.spec.end_time,
                "write_interval_s": record.spec.write_interval,
                "suggested_additional_time_s": _whole_intervals(
                    record.spec.end_time - checkpoint["time"],
                    record.spec.write_interval,
                ),
                "partial_times": checkpoint["quarantine"],
                "requires_rollback_confirmation": rollback,
                "observed_solver_time_s": observed_time,
                "progress_after_checkpoint_s": max(
                    0.0, progress_time - checkpoint["time"]
                ),
                "proof_kind": candidate.get("proof_kind", "guarded_exit"),
                "verification_note": (
                    "Legacy saved fields were parsed and fingerprinted after the recorded execution stopped; byte identity before this check is unverified"
                    if candidate.get("proof_kind") == "legacy_reverified"
                    else "Fields were parsed and fingerprinted after process absence was proved; pre-crash completion and pre-crash byte identity are unverified"
                    if candidate.get("proof_kind") == "recovered_after_process_absence"
                    else "Saved field bytes match the guardian's stopped-execution receipt"
                ),
            }

    def adopt_continuation(
        self, source_id, record_path, *, expected_sha256, key, checkpoint_sha256
    ):
        """Bind a new frozen solver version to an unchanged source checkpoint."""
        with self._mutex:
            self._ready()
            path = Path(record_path).resolve()
            if not path.is_relative_to(self.root):
                raise JobError("Continuation record must belong to this project")
            payload = {
                "op": "adopt_continuation",
                "source_job_id": source_id,
                "record": path.relative_to(self.root).as_posix(),
                "sha256": expected_sha256,
                "checkpoint_sha256": checkpoint_sha256,
            }
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            source = self.get(source_id)
            if source.get("method") == QUICK_ESTIMATE:
                raise JobError("A Quick estimate is not continued; solve it again")
            if (
                source["status"] != "finished"
                or self._active == source_id
                or (source.get("result") or {}).get("processes_stopped") is not True
            ):
                raise JobError("Stop or recover the source solve before continuing it")
            candidate = source.get("resume_candidate")
            if not candidate or _digest(candidate) != checkpoint_sha256:
                raise JobError(
                    "Saved checkpoint selection is stale; verify saved writes again"
                )
            old = self._verify_record(source)
            self._verify_mesh(source)
            self._verify_resume_source(source, candidate, old)
            new = load_run_record(path)
            if _sha(path) != expected_sha256:
                raise JobError("Stale continuation run checksum")
            old_inputs = {
                x["path"]: x
                for x in old.data["inputs"]
                if x["path"].startswith("inputs/generated/")
                and x["path"] != "inputs/generated/system/controlDict"
            }
            new_inputs = {
                x["path"]: x
                for x in new.data["inputs"]
                if x["path"].startswith("inputs/generated/")
                and x["path"] != "inputs/generated/system/controlDict"
            }
            if (
                old_inputs != new_inputs
                or old.spec.n_cores != new.spec.n_cores
                or new.spec.end_time <= candidate["checkpoint"]["time"]
            ):
                raise JobError(
                    "Continuation must preserve all physical and mesh inputs and advance absolute time"
                )
            # Its saves are counted from its saved time, which must be the verified
            # checkpoint's own: a version prepared with any other start time is refused.
            from shipcfd.config import load_batch_config

            started = load_batch_config(new.path.parent / "inputs/config.yaml").solver.start_time
            if started != candidate["checkpoint"]["time"]:
                raise JobError(
                    "Continuation must start at the verified checkpoint time"
                )

            # Only endTime/writeInterval may differ between the two frozen
            # control dictionaries, with the window of animation frames that
            # follows the end time; all other solver settings remain exact.
            def normalized_control(record):
                text = (
                    record.path.parent / "inputs/generated/system/controlDict"
                ).read_text()
                for setting in ("endTime", "writeInterval"):
                    text, count = re.subn(
                        rf"(?m)^({setting}\s+)[^;\n]+;", r"\g<1>__continuation__;", text
                    )
                    if count != 1:
                        raise JobError("Frozen continuation controls are unsupported")
                return animation_frames.normalized(text)

            if normalized_control(old) != normalized_control(new):
                raise JobError(
                    "Continuation changed solver controls other than end time and write interval"
                )
            job_id = new.data["run_id"]
            if job_id in self._jobs:
                raise JobError("This continuation version already has another job")
            state = {
                "job_id": job_id,
                "record": payload["record"],
                "input_sha256": expected_sha256,
                "until": "solve",
                "phase": "solve",
                "status": "waiting",
                "outcome": None,
                "mesh_attempts": 0,
                "accepted_mesh": copy.deepcopy(source["accepted_mesh"]),
                "active_attempt": None,
                "result": None,
                "resume_source": copy.deepcopy(candidate),
                "continued_from": source_id,
            }
            self._commit(
                state,
                "new immutable solver version bound to the selected saved checkpoint; no initialization",
                key=key,
                payload=payload,
            )
            return self.get(job_id)

    def adopt_mesh(self, source_id, record_path, *, expected_sha256, key):
        """Reuse only byte-identical mesh inputs with a new frozen controlDict.

        The service also checks entered settings. Core count is part of the
        frozen inputs and cannot change when reusing a decomposed mesh.
        """
        with self._mutex:
            self._ready()
            path = Path(record_path).resolve()
            if not path.is_relative_to(self.root):
                raise JobError("record must belong to this project")
            relative = path.relative_to(self.root).as_posix()
            payload = {
                "op": "adopt_mesh",
                "source_job_id": source_id,
                "record": relative,
                "sha256": expected_sha256,
            }
            # Complete a legacy adoption interrupted after its submit event,
            # retaining that durable key's original payload.
            legacy = {
                "op": "submit",
                "record": relative,
                "sha256": expected_sha256,
                "until": "mesh",
            }
            if self._keys.get(key, (None,))[0] == _digest(legacy):
                payload = legacy
            repeated = self._repeated(key, payload)
            if repeated is not None and repeated["accepted_mesh"]:
                return repeated
            source = self.get(source_id)
            if (
                source["status"] not in {"waiting", "finished", "paused"}
                or self._active == source_id
            ):
                raise JobError("Stop the source case before reusing its mesh")
            self._verify_mesh(source)
            old = self._verify_record(source)
            new = load_run_record(path)
            if _sha(path) != expected_sha256:
                raise JobError("stale input revision")

            def mesh_inputs(record):
                return [
                    f
                    for f in record.data["inputs"]
                    if f["path"].startswith("inputs/generated/")
                    and f["path"] != "inputs/generated/system/controlDict"
                ]

            if mesh_inputs(old) != mesh_inputs(new):
                raise JobError("Mesh-relevant frozen inputs differ; build a new mesh")
            if repeated is not None:
                if (
                    repeated["status"] not in {"queued", "paused"}
                    or self._active == repeated["job_id"]
                ):
                    raise JobError(
                        "Stop or recover the saved solver version before adopting its mesh"
                    )
                state = repeated
            else:
                job_id = new.data["run_id"]
                if job_id in self._jobs:
                    raise JobError(
                        "this prepared run already has a job; use it or prepare a new run"
                    )
                state = {
                    "job_id": job_id,
                    "record": relative,
                    "input_sha256": expected_sha256,
                    "until": "mesh",
                    "phase": "solve",
                    "status": "waiting",
                    "outcome": None,
                    "mesh_attempts": 0,
                    "accepted_mesh": None,
                    "active_attempt": None,
                    "result": None,
                }
            state.update(
                accepted_mesh=copy.deepcopy(source["accepted_mesh"]),
                phase="solve",
                status="waiting",
                control_from_record=True,
            )
            self._commit(
                state,
                "accepted mesh reused with separately frozen solver settings",
                key=key,
                payload=payload,
            )
            return self.get(state["job_id"])

    def events(self, *, after=0, job_id=None, limit=200):
        with self._mutex:
            self._ready()
            if (
                type(after) is not int
                or after < 0
                or type(limit) is not int
                or not 1 <= limit <= 1000
            ):
                raise JobError("invalid event cursor/limit")
            return copy.deepcopy(
                [
                    e
                    for e in self._events
                    if e["seq"] > after
                    and (job_id is None or e["state"]["job_id"] == job_id)
                ][:limit]
            )

    def submit(
        self, record_path: Path, *, expected_sha256: str, key: str, until="mesh"
    ):
        with self._mutex:
            self._ready()
            path = Path(record_path).resolve()
            if not path.is_relative_to(self.root) or until not in {"mesh", "solve"}:
                raise JobError(
                    "record must belong to this project; until must be mesh or solve"
                )
            relative = path.relative_to(self.root).as_posix()
            payload = {
                "op": "submit",
                "record": relative,
                "sha256": expected_sha256,
                "until": until,
            }
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            record = load_run_record(path)
            if _sha(path) != expected_sha256:
                raise JobError("stale input revision")
            job_id = record.data["run_id"]
            if job_id in self._jobs:
                raise JobError(
                    "this prepared run already has a job; use it or prepare a new run"
                )
            state = {
                "job_id": job_id,
                "record": relative,
                "input_sha256": expected_sha256,
                "until": until,
                "phase": "mesh",
                "status": "queued",
                "outcome": None,
                "mesh_attempts": 0,
                "accepted_mesh": None,
                "active_attempt": None,
                "result": None,
            }
            reason = "submitted"
            if record.method == QUICK_ESTIMATE:
                state["method"] = QUICK_ESTIMATE
                source = self._mesh_of_another_speed(record)
                if source is not None:
                    reason = self._use_mesh_of(state, source)
            self._commit(state, reason, key=key, payload=payload)
            return self.get(job_id)

    @staticmethod
    def _use_mesh_of(state, source):
        """Give a job that waits for a mesh the accepted mesh of ``source``; the reason to record."""
        state.update(
            accepted_mesh=copy.deepcopy(source["accepted_mesh"]),
            phase="solve",
            status="queued" if state["until"] == "solve" else "waiting",
            control_from_record=True,
            fields_from_record=True,
        )
        return f"accepted mesh of {source['job_id']} shared: the same case at another speed"

    def _mesh_of_another_speed(self, record):
        """The latest Quick estimate job of this project whose accepted mesh is the one that
        ``record`` would build, or None.

        The cases of a list of speeds are prepared for one mesh, sized for the highest speed.
        Their generated files may differ in the initial fields (``0.orig``) and in the controls,
        which no meshing program reads into the mesh; every other generated file must be the same
        byte for byte, the prepared hull, the mesh dictionaries and the decomposition included.
        The files of the accepted mesh must be those that were accepted."""

        def mesh_inputs(data):
            return [
                f
                for f in data["inputs"]
                if f["path"].startswith("inputs/generated/")
                and f["path"] != "inputs/generated/system/controlDict"
                and not f["path"].startswith("inputs/generated/0.orig/")
            ]

        wanted = mesh_inputs(record.data)
        seen = set()
        for event in reversed(self._events):
            job_id = event["state"]["job_id"]
            state = self._jobs.get(job_id)
            if job_id in seen or state is None or job_id == record.data["run_id"]:
                continue
            seen.add(job_id)
            if state.get("method") != QUICK_ESTIMATE or not state.get("accepted_mesh"):
                continue
            try:
                if mesh_inputs(self._verify_record(state).data) != wanted:
                    continue
                self._verify_mesh(state)
            except (JobError, RunRecordError, OSError):
                continue                    # missing or changed: not a mesh to build on
            return state
        return None

    def start_solve(self, job_id, *, expected_sha256: str, key: str):
        with self._mutex:
            self._ready()
            payload = {"op": "solve", "job_id": job_id, "sha256": expected_sha256}
            repeated = self._repeated(key, payload)
            if repeated is not None:
                return repeated
            state = self.get(job_id)
            if expected_sha256 != state["input_sha256"]:
                raise JobError("stale input revision")
            if state["phase"] != "solve" or state["status"] != "waiting":
                raise JobError("job is not waiting with an accepted mesh")
            self._verify_record(state)
            self._verify_mesh(state)
            state["status"], state["until"] = "queued", "solve"
            self._commit(state, "solve queued", key=key, payload=payload)
            return self.get(job_id)

    def stop(self, job_id, *, expected=None, revision=None, now=False, hold=False):
        """Cancel a job that has not started, or ask a running one to stop.

        A running solve is asked to finish its time step and save it before it
        ends. `now` ends that wait for a job that is already stopping:
        the solver is stopped at once. `hold` also pauses the queued requests,
        as closing the application does, so that none starts when this job ends.

        `expected` names the statuses the caller's decision was made for, and
        `revision` the state it was made on (`revision()`, `snapshot`). The
        worker starts and ends jobs under this same lock, so a request
        confirmed for a queued job never stops one that has started, a stop
        confirmed for a running job never cancels one that has since ended,
        and neither acts on a later request or attempt of the same job, such
        as the solve queued after its mesh or the second mesh attempt queued
        after a failed first one.
        """
        with self._mutex:
            state = self.get(job_id)
            if expected is not None and state["status"] not in expected:
                raise JobStateChanged(state["status"])
            if revision is not None and self._revisions[job_id] != revision:
                raise JobStateChanged(state["status"], replaced=True)
            if now:
                if state["status"] != "stop_requested":
                    raise JobStateChanged(state["status"])
                self._cancel.now.set()
                self._commit(state, "immediate stop requested")
                return self.get(job_id)
            if state["status"] in {"queued", "waiting", "paused"}:
                state["status"], state["outcome"] = "finished", "cancelled"
            elif state["status"] == "running":
                state["status"] = "stop_requested"
                self._cancel.set()
            else:
                return state
            self._commit(state, "stop requested")
            if hold:
                for original in list(self._jobs.values()):
                    if original["status"] == "queued":
                        queued = copy.deepcopy(original)
                        queued["status"] = "paused"
                        self._commit(queued, "paused; explicit resume required")
            return self.get(job_id)

    def resolve_interrupted(
        self,
        job_id,
        *,
        processes_confirmed_absent: bool,
        note: str,
        absence_evidence=None,
    ):
        """Trusted runtime/operator confirmation; no process discovery or killing."""
        with self._mutex:
            state = self.get(job_id)
            if state["status"] != "recovery_required" or self._active is not None:
                raise JobError("job is not available for recovery")
            if (
                processes_confirmed_absent is not True
                or not isinstance(note, str)
                or not note.strip()
            ):
                raise JobError("verified absence and a recovery note are required")
            state["status"], state["outcome"] = "finished", "interrupted"
            # Process absence is explicitly established by the caller before
            # examining any saved timestep; a PID or log alone is insufficient.
            proof_sha256 = (state.get("result") or {}).get("mesh_proof_sha256")
            fields_sha256 = (state.get("result") or {}).get("fields_proof_sha256")
            deadline = time.monotonic() + 150

            def check_budget():
                if time.monotonic() >= deadline:
                    raise JobError(
                        "Interrupted-run verification exceeded its 150-second interactive budget; storage throughput or saved-history size prevents interactive verification"
                    )

            quick = state.get("method") == QUICK_ESTIMATE and state["phase"] == "solve"
            try:
                record = self._verify_record(state)
                if quick:
                    # No saved iteration is looked for: its solve always starts from the first.
                    raise JobError("a Quick estimate is not continued; start its solve again")
                if state["phase"] == "solve" and proof_sha256 is None:
                    proof_sha256 = self._recover_mesh_receipt(state, check_budget)
                if state["phase"] == "solve" and fields_sha256 is None:
                    attempt = _owned(self.root, state["active_attempt"])
                    native_result_path = _owned(attempt, "native-result.json")
                    if native_result_path.exists():
                        native_result = json.loads(native_result_path.read_text())
                        if (
                            not isinstance(native_result, dict)
                            or native_result.get("processes_stopped") is not True
                            or native_result.get("mesh_proof_sha256") != proof_sha256
                        ):
                            raise JobError(
                                "Guardian exit receipt does not confirm the stopped solver and mesh"
                            )
                        fields_sha256 = native_result.get("fields_proof_sha256")
                    # An existing anchored exit proof is never replaced by a
                    # fresh snapshot after a checksum/owner mismatch. Only a
                    # genuinely absent final proof may take the crash path.
                    if fields_sha256 is None:
                        if (attempt / "native-fields.json").exists():
                            raise JobError(
                                "Unanchored guardian fields proof requires review; cannot reseal it as a crash checkpoint"
                            )
                        state["recovery_checkpoint"] = self._recover_saved_fields(
                            state,
                            record,
                            proof_sha256,
                            absence_evidence,
                            deadline=deadline,
                        )
                checkpoint = self._record_checkpoint(
                    state,
                    record,
                    proof_sha256,
                    fields_sha256,
                    recovery=state.get("recovery_checkpoint"),
                    deadline=deadline,
                )
            except (JobError, RunRecordError, OSError, ValueError) as exc:
                state.pop("resume_candidate", None)
                checkpoint = "unavailable"
                note += f"; {exc}" if quick else f"; saved-write verification unavailable: {exc}"
            # A malformed checksum cannot survive into StageResult and block
            # a queue whose process absence was already confirmed, including
            # when there is no complete write to verify in the first place.
            if not isinstance(fields_sha256, str) or not re.fullmatch(
                r"[0-9a-f]{64}", fields_sha256
            ):
                fields_sha256 = None
            result = StageResult(
                None,
                True,
                detail="Processes confirmed absent: " + note,
                checkpoint=checkpoint,
                mesh_proof_sha256=proof_sha256,
                fields_proof_sha256=fields_sha256,
            )
            state["result"] = dataclasses.asdict(result)
            result_path = _owned(self.root, state["active_attempt"]) / "result.json"
            if result_path.exists():
                _atomic_write(
                    result_path.with_name(
                        "recovery-original-result-" + uuid.uuid4().hex + ".json"
                    ),
                    result_path.read_bytes(),
                )
            _atomic_write(
                result_path,
                _json_bytes(state["result"]),
            )
            self._commit(state, "processes confirmed absent: " + note)
            return self.get(job_id)

    def _recover_mesh_receipt(self, state, check=None):
        """Read a pre-solver guardian receipt only after explicit absence proof."""
        attempt = _owned(self.root, state["active_attempt"])
        receipt_path = _owned(attempt, "native-mesh-receipt.json")
        if not receipt_path.is_file():
            return None
        receipt = json.loads(receipt_path.read_text())
        request = json.loads(_owned(attempt, "request.json").read_text())
        if not isinstance(receipt, dict) or not isinstance(request, dict):
            raise JobError("Interrupted solver's pre-solver mesh receipt is malformed")
        if (
            receipt.get("schema") != "shipcfd.initialized-mesh-receipt/1"
            or receipt.get("input_request_sha256") != _sha(attempt / "request.json")
            or receipt.get("accepted_mesh_sha256") != _digest(state["accepted_mesh"])
            or receipt.get("guardian_sha256") != request.get("guardian_sha256")
            or not request.get("guardian_sha256")
            or receipt.get("native_request_sha256")
            != _sha(_owned(attempt, "native-request.json"))
            or receipt.get("owner_sha256") != _sha(_owned(attempt, "native-owner.json"))
        ):
            raise JobError(
                "Interrupted solver's pre-solver mesh receipt does not match its frozen launch"
            )
        proof_sha256 = receipt.get("mesh_proof_sha256")
        if (
            not isinstance(proof_sha256, str)
            or len(proof_sha256) != 64
            or any(c not in "0123456789abcdef" for c in proof_sha256)
        ):
            raise JobError("Interrupted solver mesh receipt has an invalid checksum")
        self._verify_initialized_mesh(state, attempt, request, proof_sha256, check)
        return proof_sha256

    def _verify_record(self, state):
        path = _owned(self.root, state["record"])
        record = load_run_record(path)
        if _sha(path) != state["input_sha256"]:
            raise JobError("queued input revision changed")
        return record

    def _verify_mesh(self, state, check=None):
        mesh = state["accepted_mesh"]
        if not isinstance(mesh, dict):
            raise JobError("no accepted mesh")
        case = _owned(self.root, mesh["case"])
        if (
            self._case_inventory(
                self.root,
                (p for p in case.rglob("*") if p.is_file()),
                verify_check=check,
            )
            != mesh["files"]
        ):
            raise JobError("accepted mesh changed")
        return case

    def _resource_plan(self, state, record, source):
        if self.resource_provider is None:
            return None
        phase = state["phase"]
        mesh = state.get("accepted_mesh")
        prepared = (mesh or {}).get("workers", record.spec.n_cores)
        cells = None
        if phase == "mesh":
            cells = round(estimate_cell_count(record.manifest.domain)["total"])
        else:
            try:
                cells = parse_checkmesh(source / "log.checkMesh").n_cells
            except (OSError, MeshGateError):
                pass
        with self._mutex:
            attempts = list(dict.fromkeys(
                old["active_attempt"] for event in reversed(self._events)
                if (old := event["state"]).get("active_attempt")
                and old["phase"] == phase and old.get("outcome") == "failed"
                and (old.get("result") or {}).get("processes_stopped") is True
                and (old["job_id"] == state["job_id"] if phase == "mesh"
                     else (old.get("accepted_mesh") or {}).get("case") == mesh["case"])
            ))
        prior = next((found for path in attempts
                      if (found := memory_failure(_owned(self.root, path), phase))), None)
        checkpoint = (state.get("resume_source") or {}).get("checkpoint", {})
        plan = stage_resources(
            self.resource_provider(), phase, cells, prepared,
            automatic=bool(state.get("automatic_retry") or self.automatic_resources(state["job_id"])),
            prior=prior, checkpoint_workers=checkpoint.get("n_cores"),
        )
        plan["source_workers"] = prepared
        if phase == "solve" and plan["workers"] != prepared and not checkpoint:
            marker = source / MESH_RECONSTRUCTION_RECORD
            plan["repartition"] = True
            plan["needs_global_copy"] = prepared > 1 and (
                not marker.is_file() or marker.read_text().strip() != "succeeded"
            )
        return plan

    def _prepare_attempt(self, state):
        from shipcfd.domain import estimate_hull_yplus
        from shipcfd.mesh_gate import MESH_RETRY_N_LAYER_ITER, MESH_RETRY_N_LAYERS
        from shipcfd.meshing import rewrite_snappy_for_retry

        record = self._verify_record(state)
        target = _owned(self.root, state["active_attempt"])
        target.mkdir(parents=True, exist_ok=False)
        if state["phase"] == "mesh":
            source = record.path.parent / "inputs/generated"
            mesh_source = source
            prefix = "inputs/generated/"
            inventory = record.data["inputs"]
        else:
            source = self._verify_mesh(state)
            mesh_source = source
            prefix = source.relative_to(self.root).as_posix() + "/"
            inventory = state["accepted_mesh"]["files"]
            if state.get("resume_source"):
                source = self._verify_resume_source(
                    state, state["resume_source"], record
                )
                prefix = source.relative_to(self.root).as_posix() + "/"
                inventory = state["resume_source"]["files"]
        source_paths = (
            case_paths(source)
            if state.get("resume_source", {}).get("copy_scope") == "checkpoint-and-histories/1"
            else source.rglob("*")
        )
        if any(p.is_symlink() for p in source_paths):
            raise JobError("case inputs must not contain symlinks")
        expected = [
            {**f, "path": f["path"][len(prefix) :]}
            for f in inventory
            if f["path"].startswith(prefix)
        ]
        if (
            self._case_inventory(
                source,
                continuation_paths(source, state["resume_source"]["checkpoint"])
                if state.get("resume_source", {}).get("copy_scope")
                == "checkpoint-and-histories/1"
                else (p for p in source.rglob("*") if p.is_file()),
            )
            != expected
        ):
            raise JobError("frozen generated input set changed")
        if (
            state["phase"] == "solve"
            and state.get("resume_source", {}).get("copy_scope")
            == "checkpoint-and-histories/1"
        ):
            needed = sum(item["size"] for item in expected)
            if shutil.disk_usage(target).free < needed + max(
                64 * 1024 * 1024, needed // 20
            ):
                raise JobError(
                    "Not enough free disk space for a separate continuation checkpoint and mesh; the source was retained"
                )
            (target / "case").mkdir()
            for item in expected:
                relative = item["path"]
                destination = _owned(target / "case", relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                self._copy_case(_owned(source, relative), destination)
        else:
            shutil.copytree(source, target / "case", copy_function=self._copy_case)
        if (
            self._case_inventory(
                target / "case",
                (p for p in (target / "case").rglob("*") if p.is_file()),
            )
            != expected
        ):
            raise JobError("case changed while being copied")
        if (
            state.get("control_from_record")
            and state["phase"] == "solve"
            and not state.get("resume_source")
        ):
            _atomic_write(
                target / "case/system/controlDict",
                (
                    record.path.parent / "inputs/generated/system/controlDict"
                ).read_bytes(),
            )
        if state.get("fields_from_record") and state["phase"] == "solve":
            fields = target / "case/0.orig"
            shutil.rmtree(fields)
            shutil.copytree(
                record.path.parent / "inputs/generated/0.orig", fields, copy_function=self._copy_case
            )
        plan = self._resource_plan(state, record, mesh_source)
        if plan:
            _atomic_write(target / "resource-plan.json", _json_bytes(plan))
            if plan["execution_block"]:
                raise _ResourceBlocked(plan["execution_block"])
        if plan and not state.get("resume_source") and plan["workers"] != plan["source_workers"]:
            dictionary = target / "case/system/decomposeParDict"
            text, matches = re.subn(r"(?m)^(\s*numberOfSubdomains\s+)\d+(\s*;)",
                                    lambda m: m[1] + str(plan["workers"]) + m[2],
                                    dictionary.read_text())
            if matches != 1:
                raise _ResourceBlocked("The saved decomposition dictionary cannot be adjusted unambiguously.")
            _atomic_write(dictionary, text.encode())
        yplus = record.manifest.domain.yplus_estimate
        if state["phase"] == "mesh" and state["mesh_attempts"] == 2:
            if record.method == QUICK_ESTIMATE:
                raise JobError("A Quick estimate mesh is not made again with fewer layers")
            rewrite_snappy_for_retry(
                target / "case",
                record.manifest.domain,
                MESH_RETRY_N_LAYERS,
                MESH_RETRY_N_LAYER_ITER,
            )
            yplus = estimate_hull_yplus(
                record.manifest.domain,
                record.manifest.L_pp_used,
                record.manifest.nu_water,
                MESH_RETRY_N_LAYERS,
            )
        if state["phase"] == "mesh":
            shutil.copytree(
                target / "case", target / "inputs", copy_function=self._copy_case
            )
        resume = state.get("resume_source") if state["phase"] == "solve" else None
        restart_controls = None
        if resume:
            restart_controls = prepare_continuation(
                target / "case",
                resume["checkpoint"],
                target.name,
                end_time=record.spec.end_time,
                write_interval=record.spec.write_interval,
            )
        request = {
            "phase": state["phase"],
            **({"resource_plan": plan} if plan else {}),
            "input_sha256": state["input_sha256"],
            "runner": self.runner_identity,
            "guardian_sha256": _sha(Path(native_worker.__file__)),
            "yplus_estimate": yplus,
            "end_time": solve_end(record),
            "accepted_mesh_sha256": _digest(state["accepted_mesh"])
            if state.get("accepted_mesh")
            else None,
            "resume": copy.deepcopy(resume),
            "restart_controls": restart_controls,
            "control_dict": (target / "case/system/controlDict").read_text(),
            "case_files": self._case_inventory(
                target, (p for p in (target / "case").rglob("*") if p.is_file())
            ),
        }
        _atomic_write(target / "request.json", _json_bytes(request))
        return StageContext(
            state["job_id"],
            state["phase"],
            target,
            target / "case",
            record.path,
            state["mesh_attempts"],
            yplus,
            solve_end(record),
            plan["workers"] if plan else (resume["checkpoint"]["n_cores"] if resume else record.spec.n_cores),
            resume["checkpoint"]["time"] if resume else None,
            _sha(target / "request.json"),
            request["accepted_mesh_sha256"],
            resume["mesh_files"] if resume else None,
            plan,
        )

    @contextmanager
    def native_display_slot(self, *, solve_job=None, solve_attempt=None):
        """Reserve the native worker for a private display conversion.

        The mutex is held only for reservation changes, so progress, Stop and
        shutdown remain responsive. The service's normal pump resumes queued
        stages after this context exits.

        A caller that identifies the exact owned running solve may share its
        slot for a bounded private display copy. Mesh stages and other solve
        attempts cannot grant this exception. New stages still wait, and an
        unconfirmed display exit retains the reservation.
        """
        with self._mutex:
            self._ready()
            active = self._jobs.get(self._active, {})
            same_solve = (
                solve_job is not None and self._active == solve_job
                and active.get("phase") == "solve"
                and active.get("status") in {"running", "stop_requested"}
                and active.get("active_attempt") == solve_attempt
            )
            if (self._active is not None and not same_solve) or self._display_active or any(
                s["status"] == "recovery_required" for s in self._jobs.values()
            ):
                raise JobBusy("Wait for the active stage or recovery to finish before generating 3D surfaces")
            self._display_active = True
        lease = {"processes_stopped": True}
        try:
            yield lease
        finally:
            with self._mutex:
                # Unknown native exit keeps the slot blocked until shutdown.
                self._display_active = lease["processes_stopped"] is not True

    def run_next(self):
        """Perform at most one mesh attempt or solve; callers schedule pumping."""
        with self._mutex:
            self._ready()
            if self._active is not None or self._display_active or any(
                s["status"] == "recovery_required" for s in self._jobs.values()
            ):
                raise JobBusy(
                    "an active or unreconciled operation owns the worker slot"
                )
            state = next(
                (
                    copy.deepcopy(s)
                    for s in self._jobs.values()
                    if s["status"] == "queued"
                ),
                None,
            )
            if state is None:
                return None
            if state["phase"] == "mesh" and state.get("method") == QUICK_ESTIMATE:
                # Speeds sent together wait here while the first of them is meshed. A record that
                # cannot be read is left to the attempt below, which reports it.
                try:
                    source = self._mesh_of_another_speed(self._verify_record(state))
                except (JobError, RunRecordError, OSError):
                    source = None
                if source is not None:
                    self._commit(state, self._use_mesh_of(state, source))
                    if state["status"] == "waiting":
                        return self.get(state["job_id"])
            if state["phase"] == "mesh":
                state["mesh_attempts"] += 1
            record = _owned(self.root, state["record"])
            part = "mesh" if state["phase"] == "mesh" else "solve"
            attempt = record.parent / part / uuid.uuid4().hex
            state["active_attempt"] = attempt.relative_to(self.root).as_posix()
            state.pop("resume_candidate", None)
            state["status"] = "running"
            self._cancel = StopSignal()
            self._commit(state, "attempt launch intent")
            self._active = state["job_id"]
        runner_entered = False
        try:
            context = self._prepare_attempt(state)
            if self._cancel.is_set():
                raise _CancelledPreparation
            runner_entered = True
            result = self.runner(context, self._cancel)
            if not isinstance(result, StageResult):
                raise JobError("runner returned no valid termination evidence")
            with self._mutex:
                current = self.get(state["job_id"])
                if result.processes_stopped and current["phase"] == "solve" and not result.resource_blocked_before_launch:
                    # The process receipt is authoritative. Checkpoint discovery
                    # is separate and never upgrades a failed solve to success.
                    try:
                        checkpoint = (
                            "unavailable"
                            if (result.returncode == 0 and result.normal_end_reached)
                            or current.get("method") == QUICK_ESTIMATE
                            else self._record_checkpoint(
                                current,
                                self._verify_record(current),
                                result.mesh_proof_sha256,
                                result.fields_proof_sha256,
                            )
                        )
                    except (JobError, RunRecordError, OSError, ValueError) as exc:
                        current.pop("resume_candidate", None)
                        pending = bool(result.mesh_proof_sha256 and not result.fields_proof_sha256)
                        checkpoint = "unverified" if pending else "unavailable"
                        result = dataclasses.replace(
                            result,
                            detail=result.detail
                            + f"; saved-write verification {'pending' if pending else 'unavailable'}: {exc}",
                        )
                    result = dataclasses.replace(result, checkpoint=checkpoint)
                    result = self._stop_save_outcome(current, result)
                _atomic_write(
                    context.attempt_dir / "result.json",
                    _json_bytes(dataclasses.asdict(result)),
                )
                current["result"] = dataclasses.asdict(result)
                if result.processes_stopped is not True:
                    current["status"] = "recovery_required"
                elif current["status"] == "stop_requested" or self._cancel.is_set():
                    current["status"], current["outcome"] = "finished", "cancelled"
                elif type(result.returncode) is not int or result.returncode != 0:
                    self._failed_attempt(current)
                elif current["phase"] == "mesh" and result.mesh_checks_passed is True:
                    case = context.case_dir
                    current["accepted_mesh"] = {
                        "case": case.relative_to(self.root).as_posix(),
                        **({"workers": context.n_cores} if context.resource_plan else {}),
                        "files": self._case_inventory(
                            self.root, (p for p in case.rglob("*") if p.is_file())
                        ),
                    }
                    current["phase"] = "solve"
                    current["status"] = (
                        "queued" if current["until"] == "solve" else "waiting"
                    )
                elif current["phase"] == "solve" and result.normal_end_reached is True:
                    current["status"], current["outcome"] = "finished", "completed"
                else:
                    self._failed_attempt(current)
                self._commit(current, result.detail or "attempt finished")
                return self.get(state["job_id"])
        except _ResourceBlocked as exc:
            with self._mutex:
                current = self.get(state["job_id"])
                result = StageResult(125, True, detail=str(exc), retry_allowed=False,
                                     checkpoint="unavailable", resource_blocked_before_launch=True)
                _atomic_write(attempt / "result.json", _json_bytes(dataclasses.asdict(result)))
                current.update(status="finished", outcome="failed", result=dataclasses.asdict(result))
                self._commit(current, str(exc))
                return self.get(state["job_id"])
        except _CancelledPreparation:
            # This exception is raised only by our prelaunch copy/inventory or
            # by accepted-mesh hashing after the runner confirmed all children stopped.
            with self._mutex:
                current = self.get(state["job_id"])
                result = StageResult(
                    None,
                    True,
                    detail="Cancelled while verifying or copying case files; partial attempt retained",
                )
                attempt.mkdir(parents=True, exist_ok=True)
                _atomic_write(
                    attempt / "result.json", _json_bytes(dataclasses.asdict(result))
                )
                if not runner_entered and current.get("resume_source"):
                    current["cancelled_before_launch"] = current["active_attempt"]
                current.update(
                    status="finished",
                    outcome="cancelled",
                    result=dataclasses.asdict(result),
                )
                self._commit(current, result.detail)
                return self.get(state["job_id"])
        except Exception as exc:
            with self._mutex:
                current = self.get(state["job_id"])
                # Without a runner's confirmed termination, an exception may
                # conceal a live child; block the slot for explicit recovery.
                current["status"] = "recovery_required"
                self._commit(current, f"attempt interrupted: {exc}")
            raise JobError(str(exc)) from exc
        finally:
            with self._mutex:
                self._active = None

    @staticmethod
    def _failed_attempt(state):
        if (
            state["phase"] == "mesh"
            and state["mesh_attempts"] < 2
            and state.get("method") != QUICK_ESTIMATE
            and (state.get("result") or {}).get("retry_allowed", True)
        ):
            state["status"] = "queued"
        else:
            state["status"], state["outcome"] = "finished", "failed"
