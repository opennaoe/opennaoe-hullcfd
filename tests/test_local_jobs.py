# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Queue integration with real prepared cases and controlled stage runners."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from shipcfd.local_jobs import (
    JobBusy,
    JobError,
    JobStateChanged,
    LocalJobs,
    StageResult,
)
from shipcfd.run_record import prepare_run

pytest_plugins = ("tests.test_run_record",)


@pytest.fixture
def prepared(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


class FixtureRunner:
    def __init__(self, results=None):
        self.calls = []
        self.results = iter(results) if results is not None else None

    def __call__(self, context, stop):
        self.calls.append(context)
        (context.case_dir / "log.fixture").write_text(f"{context.phase} complete\n")
        if self.results is not None:
            return next(self.results)
        return StageResult(
            0,
            True,
            mesh_checks_passed=True,
            normal_end_reached=True,
            detail="test fixture, no CFD solve",
        )


def submit(queue, prepared, *, key="first", until="mesh"):
    path, digest = prepared
    return queue.submit(path, expected_sha256=digest, key=key, until=until)


def test_duplicate_requests_and_reopen_do_not_repeat_work(prepared, tmp_path):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        assert submit(queue, prepared) == state
        with pytest.raises(JobError, match="different payload"):
            submit(queue, prepared, until="solve")
        with pytest.raises(JobError, match="already has a job"):
            submit(queue, prepared, key="new-click")
        assert queue.run_next()["status"] == "waiting"
        seq = queue.events()[-1]["seq"]
        assert queue.run_next() is None
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        assert submit(queue, prepared)["status"] == "waiting"
        assert queue.events(after=seq) == []
        assert queue.run_next() is None
    assert len(runner.calls) == 1


def test_private_display_reserves_native_slot_without_blocking_queue_reads(prepared, tmp_path):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/display-slot") as queue:
        submitted = submit(queue, prepared)
        with pytest.raises(RuntimeError, match="conversion failed"), queue.native_display_slot():
            assert queue.get(submitted["job_id"])["status"] == "queued"
            with pytest.raises(JobBusy):
                queue.run_next()
            with pytest.raises(JobBusy), queue.native_display_slot():
                pass
            assert runner.calls == []
            raise RuntimeError("conversion failed")
        assert queue.run_next()["status"] == "waiting"


def test_uncertain_display_exit_keeps_the_native_slot_blocked(prepared, tmp_path):
    with LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/display-uncertain") as queue:
        state = submit(queue, prepared)
        with queue.native_display_slot() as lease:
            lease["processes_stopped"] = False
        with pytest.raises(JobBusy):
            queue.run_next()
        assert queue.get(state["job_id"])["status"] == "queued"


def test_display_may_share_only_the_identified_active_solve_and_stop_stays_responsive(prepared, tmp_path):
    started, release = threading.Event(), threading.Event()

    class Runner(FixtureRunner):
        def __call__(self, context, stop):
            if context.phase == "solve":
                started.set()
                assert release.wait(10)
            return super().__call__(context, stop)

    with LocalJobs(tmp_path, Runner(), runner_identity="fixture/concurrent-display") as queue:
        original = submit(queue, prepared)
        queue.run_next()
        queue.start_solve(original["job_id"], expected_sha256=original["input_sha256"], key="solve")
        thread = threading.Thread(target=queue.run_next)
        thread.start()
        try:
            assert started.wait(10)
            state = queue.get(original["job_id"])
            with pytest.raises(JobBusy), queue.native_display_slot():
                pass
            with pytest.raises(JobBusy), queue.native_display_slot(solve_job=state["job_id"], solve_attempt="wrong-attempt"):
                pass
            with queue.native_display_slot(solve_job=state["job_id"], solve_attempt=state["active_attempt"]):
                assert queue.get(state["job_id"])["status"] == "running"
                assert queue.stop(state["job_id"])["status"] == "stop_requested"
                with pytest.raises(JobBusy):
                    queue.run_next()
        finally:
            release.set()
            thread.join(10)
        assert not thread.is_alive()


def test_explicit_solve_and_sealed_mesh_prevent_reusing_modified_mesh(
    prepared, tmp_path
):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        mesh = queue.run_next()
        assert mesh["phase"] == "solve" and mesh["status"] == "waiting"
        accepted_case = tmp_path / mesh["accepted_mesh"]["case"]
        before = (accepted_case / "log.fixture").read_bytes()
        queue.start_solve(state["job_id"], expected_sha256=prepared[1], key="solve")
        done = queue.run_next()
        assert done["outcome"] == "completed"
        assert before == (accepted_case / "log.fixture").read_bytes()
        assert runner.calls[0].case_dir != runner.calls[1].case_dir
        assert (
            queue.start_solve(state["job_id"], expected_sha256=prepared[1], key="solve")
            == done
        )
        assert queue.run_next() is None


@pytest.mark.parametrize(
    "first,second,expected",
    [
        (
            StageResult(7, True, mesh_checks_passed=True),
            StageResult(7, True, mesh_checks_passed=True),
            "failed",
        ),
        (
            StageResult(7, True, mesh_checks_passed=True),
            StageResult(0, True, mesh_checks_passed=True),
            None,
        ),
        (
            StageResult(0, True, mesh_checks_passed=False),
            StageResult(7, True, mesh_checks_passed=True),
            "failed",
        ),
        (
            StageResult(0, True, mesh_checks_passed=None),
            StageResult(0, True, mesh_checks_passed=None),
            "failed",
        ),
    ],
)
def test_retry_is_bounded_and_preserves_each_attempt(
    prepared, tmp_path, first, second, expected
):
    runner = FixtureRunner([first, second])
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        submit(queue, prepared)
        assert queue.run_next()["status"] == "queued"
        state = queue.run_next()
        assert state["outcome"] == expected
        assert state["mesh_attempts"] == 2
        assert queue.run_next() is None
    one, two = runner.calls
    assert one.attempt_dir != two.attempt_dir
    assert (one.attempt_dir / "result.json").is_file()
    assert (two.attempt_dir / "result.json").is_file()
    assert (one.case_dir / "log.fixture").exists()
    first_dict = (one.attempt_dir / "inputs/system/snappyHexMeshDict").read_text()
    second_dict = (two.attempt_dir / "inputs/system/snappyHexMeshDict").read_text()
    assert first_dict != second_dict
    assert "nSurfaceLayers 3" in second_dict or "nSurfaceLayers     3" in second_dict


def test_zero_exit_without_normal_end_is_failed(prepared, tmp_path):
    runner = FixtureRunner(
        [
            StageResult(0, True, mesh_checks_passed=True),
            StageResult(0, True, normal_end_reached=False),
        ]
    )
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        submit(queue, prepared, until="solve")
        assert queue.run_next()["status"] == "queued"
        state = queue.run_next()
        assert state["outcome"] == "failed"
        assert state["phase"] == "solve"


def test_cancelled_queue_never_launches_and_has_no_checkpoint(prepared, tmp_path):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared, until="solve")
        cancelled = queue.stop(state["job_id"])
        assert cancelled["outcome"] == "cancelled"
        assert cancelled["result"] is None
        assert queue.run_next() is None
        assert queue.stop(state["job_id"]) == cancelled
    assert not runner.calls


@pytest.mark.parametrize("phase", ["mesh", "solve"])
def test_a_decision_for_a_queued_request_never_stops_a_started_job(
    prepared, tmp_path, phase
):
    """The job starts between the user's confirmation and the request."""
    entered, release, signals = threading.Event(), threading.Event(), []
    errors = []

    def runner(context, stop):
        if context.phase == phase:
            entered.set()
            assert release.wait(5)
            signals.append(stop.is_set())
        return StageResult(
            0, True, mesh_checks_passed=True, normal_end_reached=True
        )

    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        job = state["job_id"]
        if phase == "solve":
            assert queue.run_next()["status"] == "waiting"
            queue.start_solve(job, expected_sha256=prepared[1], key="solve")
        assert queue.get(job)["status"] == "queued"
        # A stop confirmed for a running job does not cancel a queued request.
        with pytest.raises(JobStateChanged) as changed:
            queue.stop(job, expected={"running", "stop_requested"})
        assert changed.value.status == "queued"
        assert queue.get(job)["status"] == "queued"

        def work():
            try:
                queue.run_next()
            except JobError as exc:
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        try:
            assert entered.wait(5)
            with pytest.raises(JobStateChanged) as changed:
                queue.stop(job, expected={"queued"})
            assert changed.value.status == "running"
            assert queue.get(job)["status"] == "running"
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive() and not errors
        # No stop signal reached the runner, and the job ended as an undisturbed one does.
        assert signals == [False]
        ended = queue.get(job)
        assert ended.get("outcome") != "cancelled"
        assert (ended["phase"], ended["status"]) == (
            ("solve", "waiting") if phase == "mesh" else ("solve", "finished")
        )
        # A stop confirmed for a running job does not cancel a job that has ended.
        with pytest.raises(JobStateChanged):
            queue.stop(job, expected={"running", "stop_requested"})
        assert queue.get(job) == ended


def test_a_request_that_is_still_queued_is_cancelled_when_that_is_expected(
    prepared, tmp_path
):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        seen = queue.revision(state["job_id"])
        cancelled = queue.stop(state["job_id"], expected={"queued"}, revision=seen)
        assert (cancelled["status"], cancelled["outcome"]) == ("finished", "cancelled")
        assert queue.revision(state["job_id"]) > seen
        assert queue.run_next() is None
        with pytest.raises(JobStateChanged):
            queue.stop(state["job_id"], expected={"queued"})
    assert not runner.calls


def test_revisions_identify_one_state_and_survive_reopening(prepared, tmp_path):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        job = submit(queue, prepared)["job_id"]
        first = queue.revision(job)
        states, revisions = queue.snapshot(revisions=True)
        assert [s["job_id"] for s in states] == [job] and revisions == {job: first}
        assert queue.snapshot() == states
        queue.run_next()
        later = queue.revision(job)
        assert later > first
        with pytest.raises(JobError, match="unknown job"):
            queue.revision("0" * 32)
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        assert queue.revision(job) == later


@pytest.mark.parametrize("later_request", ["solve after the mesh", "second mesh attempt"])
def test_a_decision_for_a_queued_request_never_cancels_a_later_one(
    prepared, tmp_path, later_request
):
    """Queued, run, and queued again while the confirmation is open.

    The mesh ends and its solve is queued, or the first mesh attempt fails and
    the second is queued. The status is "queued" both times; the revision the
    decision was made on tells the two requests apart.
    """
    solve = later_request == "solve after the mesh"
    runner = FixtureRunner(
        None if solve else [StageResult(1, True, detail="fixture failure")]
    )
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        job = submit(queue, prepared, until="solve" if solve else "mesh")["job_id"]
        seen = queue.revision(job)
        again = queue.run_next()
        assert again["status"] == "queued"
        assert (again["phase"], again["mesh_attempts"]) == (
            ("solve", 1) if solve else ("mesh", 1)
        )
        with pytest.raises(JobStateChanged) as changed:
            queue.stop(job, expected={"queued"}, revision=seen)
        assert changed.value.replaced and changed.value.status == "queued"
        assert queue.get(job) == again
        # The later request is cancelled by a decision made on its own state.
        cancelled = queue.stop(job, expected={"queued"}, revision=queue.revision(job))
        assert (cancelled["status"], cancelled["outcome"]) == ("finished", "cancelled")
    assert len(runner.calls) == 1


def test_a_stop_for_a_running_attempt_never_stops_a_later_one(prepared, tmp_path):
    """The first mesh attempt fails and the second is running."""
    entered, release, signals, seen = threading.Event(), threading.Event(), [], []
    errors = []

    def runner(context, stop):
        if not seen:
            # First attempt: running now; the decision is made on this state.
            seen.append(queue.revision(context.job_id))
            return StageResult(1, True, detail="fixture failure")
        entered.set()
        assert release.wait(5)
        signals.append(stop.is_set())
        return StageResult(0, True, mesh_checks_passed=True)

    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        job = submit(queue, prepared)["job_id"]
        assert queue.run_next()["status"] == "queued"

        def work():
            try:
                queue.run_next()
            except JobError as exc:
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        try:
            assert entered.wait(5)
            assert queue.get(job)["status"] == "running"
            with pytest.raises(JobStateChanged) as changed:
                queue.stop(
                    job, expected={"running", "stop_requested"}, revision=seen[0]
                )
            assert changed.value.replaced
            assert queue.get(job)["status"] == "running"
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive() and not errors
        assert signals == [False]
        assert queue.get(job)["status"] == "waiting"


def test_stop_remains_pending_until_runner_confirms_termination(prepared, tmp_path):
    entered, release = threading.Event(), threading.Event()
    errors = []

    def runner(context, stop):
        entered.set()
        assert stop.wait(5)
        assert release.wait(5)
        return StageResult(0, True, normal_end_reached=True, checkpoint="unavailable")

    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)

        def work():
            try:
                queue.run_next()
            except JobError as exc:
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        try:
            assert entered.wait(5)
            assert queue.stop(state["job_id"])["status"] == "stop_requested"
            with pytest.raises(JobBusy):
                queue.run_next()
            with pytest.raises(JobBusy):
                queue.close()
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive() and not errors
        stopped = queue.get(state["job_id"])
        assert stopped["outcome"] == "cancelled"
        assert stopped["result"]["checkpoint"] == "unavailable"


def test_uncertain_termination_blocks_other_jobs(config_path, prepared, tmp_path):
    runner = FixtureRunner([StageResult(0, False, mesh_checks_passed=True)])
    second = prepare_run(config_path, "wigley", 1, tmp_path / "runs")
    digest = hashlib.sha256(second.read_bytes()).hexdigest()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        queue.submit(second, expected_sha256=digest, key="second")
        assert queue.run_next()["status"] == "recovery_required"
        with pytest.raises(JobBusy):
            queue.run_next()
        with pytest.raises(JobError):
            queue.resolve_interrupted(
                state["job_id"], processes_confirmed_absent=False, note="unknown"
            )
        recovered = queue.resolve_interrupted(
            state["job_id"],
            processes_confirmed_absent=True,
            note="fixture has no child processes",
        )
        assert recovered["outcome"] == "interrupted"


def test_runner_exception_requires_recovery(prepared, tmp_path):
    def runner(context, stop):
        raise RuntimeError("lost worker control channel")

    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        with pytest.raises(JobError, match="lost worker"):
            queue.run_next()
        assert queue.get(state["job_id"])["status"] == "recovery_required"
        with pytest.raises(JobBusy):
            queue.run_next()


def test_second_service_cannot_own_same_project(prepared, tmp_path):
    with (
        LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/1"),
        pytest.raises(JobBusy, match="another service"),
    ):
        LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/1")


def test_stale_revision_and_changed_mesh_do_not_launch(prepared, tmp_path):
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        with pytest.raises(JobError, match="stale"):
            queue.submit(prepared[0], expected_sha256="wrong", key="stale")
        state = submit(queue, prepared)
        mesh = queue.run_next()
        case = tmp_path / mesh["accepted_mesh"]["case"]
        (case / "system/controlDict").write_text("changed")
        with pytest.raises(JobError, match="mesh changed"):
            queue.start_solve(state["job_id"], expected_sha256=prepared[1], key="solve")
    assert len(runner.calls) == 1


def test_extra_frozen_file_is_not_used(prepared, tmp_path):
    (prepared[0].parent / "inputs/generated/extra.sh").write_text("unknown input")
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
        with pytest.raises(JobError, match="input set changed"):
            queue.run_next()
        assert queue.get(state["job_id"])["status"] == "recovery_required"
    assert not runner.calls


def test_torn_tail_is_preserved_and_committed_corruption_rejected(prepared, tmp_path):
    with LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/1") as queue:
        state = submit(queue, prepared)
    journal = tmp_path / "jobs/journal.jsonl"
    original = journal.read_bytes()
    journal.write_bytes(original + b'{"torn":')
    with LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/1") as queue:
        assert queue.get(state["job_id"])["status"] == "queued"
    assert journal.read_bytes() == original
    assert next((tmp_path / "jobs").glob("torn-tail-*.bin")).read_bytes() == b'{"torn":'
    event = json.loads(original)
    event["state"]["until"] = "solve"
    journal.write_text(json.dumps(event) + "\n")
    with pytest.raises(JobError, match="damaged job journal"):
        LocalJobs(tmp_path, FixtureRunner(), runner_identity="fixture/1")


def test_process_crash_recovers_without_duplicate_runner(prepared, tmp_path):
    # The child dies after durable launch intent; the OS releases its writer lock.
    program = """
import os,sys
from pathlib import Path
from shipcfd.local_jobs import LocalJobs
def crash(context, stop):
    os._exit(19)
q=LocalJobs(Path(sys.argv[1]),crash,runner_identity="crash-fixture/1")
q.submit(Path(sys.argv[2]),expected_sha256=sys.argv[3],key="before-crash")
q.run_next()
"""
    child = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), str(prepared[0]), prepared[1]],
        timeout=15,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )
    assert child.returncode == 19, child.stderr.decode()
    runner = FixtureRunner()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        state = queue.submit(
            prepared[0], expected_sha256=prepared[1], key="before-crash"
        )
        assert state["status"] == "recovery_required"
        with pytest.raises(JobBusy):
            queue.run_next()
        assert not runner.calls


def test_failed_durable_acknowledgement_requires_reopen_and_keeps_request_identity(
    prepared, tmp_path, monkeypatch
):
    runner = FixtureRunner()
    queue = LocalJobs(tmp_path, runner, runner_identity="fixture/1")

    def full_disk(fd):
        raise OSError(errno.ENOSPC, "fixture disk full")

    with monkeypatch.context() as patch:
        patch.setattr("shipcfd.local_jobs.os.fsync", full_disk)
        with pytest.raises(OSError, match="disk full"):
            submit(queue, prepared)
        with pytest.raises(JobError, match="write failure"):
            queue.run_next()
    queue.close()
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as reopened:
        original = submit(reopened, prepared)
        assert original["status"] == "queued"
        assert len(reopened.events()) == 1
    assert not runner.calls


def test_modified_copy_is_rejected_before_runner_launch(
    prepared, tmp_path, monkeypatch
):
    import shutil

    original = shutil.copytree
    runner = FixtureRunner()

    def changed(source, destination, *args, **kwargs):
        result = original(source, destination, *args, **kwargs)
        control = Path(destination) / "system/controlDict"
        if control.is_file():
            control.write_text("changed during copy")
        return result

    monkeypatch.setattr("shipcfd.local_jobs.shutil.copytree", changed)
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        submit(queue, prepared)
        with pytest.raises(JobError, match="changed while being copied"):
            queue.run_next()
    assert not runner.calls


def test_queued_jobs_start_in_the_order_of_the_job_list(config_path, tmp_path):
    """The interface names what a queued job waits for from the order of
    the job list. The worker takes the first queued job in that order, and a job
    keeps its place when it is queued again for its solve, whenever that was asked."""
    runner = FixtureRunner()
    paths = [prepare_run(config_path, "wigley", index, tmp_path / "runs") for index in (0, 1)]
    digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
    with LocalJobs(tmp_path, runner, runner_identity="fixture/1") as queue:
        first, second = (
            queue.submit(path, expected_sha256=digest, key=f"mesh-{index}", until="mesh")["job_id"]
            for index, (path, digest) in enumerate(zip(paths, digests))
        )
        assert [s["job_id"] for s in queue.snapshot() if s["status"] == "queued"] == [first, second]
        assert queue.run_next()["job_id"] == first
        assert queue.run_next()["job_id"] == second
        # The second case's solve is asked for before the first's; the list keeps its order.
        queue.start_solve(second, expected_sha256=digests[1], key="solve-second")
        queue.start_solve(first, expected_sha256=digests[0], key="solve-first")
        assert [s["job_id"] for s in queue.snapshot() if s["status"] == "queued"] == [first, second]
        assert queue.run_next()["job_id"] == first
        assert queue.run_next()["job_id"] == second
        assert queue.run_next() is None
    assert [context.phase for context in runner.calls] == ["mesh", "mesh", "solve", "solve"]
