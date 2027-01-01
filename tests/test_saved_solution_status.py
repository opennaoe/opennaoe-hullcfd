# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Restart recovery and actionable failures, using synthetic saved fields."""

import shutil

import pytest

from tests.test_continuation_recovery import completed_service, continuation_request
from tests.test_native_runtime import eventually

pytest_plugins = ("tests.test_local_gui",)


def forget_checkpoint(service, run, *, mesh_digest=None):
    with service.queue._mutex:
        state = service.queue.get(run["run_id"])
        state.pop("resume_candidate", None)
        state.pop("recovery_checkpoint", None)
        state["result"]["mesh_proof_sha256"] = mesh_digest
        service.queue._commit(state, "synthetic earlier journal without checkpoint")
    return {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}


@pytest.mark.parametrize("legacy", [False, True])
def test_missing_journal_mesh_digest_recovers_existing_record_and_extends(
    tmp_path, form, legacy
):
    workspace, service, run, original, runtime = completed_service(
        tmp_path, form, legacy=legacy
    )
    try:
        attempt = tmp_path / original["active_attempt"]
        before = {
            p.relative_to(attempt): p.read_bytes()
            for p in attempt.rglob("*")
            if p.is_file()
        }
        request = forget_checkpoint(service, run)
        calls = len(runtime.calls)
        preview = service.continuation_preview(request)
        assert preview["can_continue"], preview
        assert preview["checkpoint_time_s"] == 2
        assert len(runtime.calls) == calls
        response = service.continue_saved(continuation_request(service, run, preview))
        eventually(
            lambda: (
                service.queue.get(response["runs"][0]["run_id"])["status"] == "finished"
            ),
            30,
        )
        assert response["checkpoint_time_s"] == 2 and response["end_time_s"] == 5
        assert all(
            (attempt / path).read_bytes() == content for path, content in before.items()
        )
    finally:
        service.close()
        workspace.close()


def test_absent_mesh_record_explains_restart_and_keeps_target_separate_from_progress(
    tmp_path, form
):
    workspace, service, run, original, runtime = completed_service(
        tmp_path, form, legacy=True
    )
    try:
        attempt = tmp_path / original["active_attempt"]
        request = forget_checkpoint(service, run)
        (attempt / "native-mesh-receipt.json").unlink()
        (attempt / "native-mesh.json").unlink()
        (attempt / "case/log.interFoam").write_text("Time = 0.2\ninterrupted\n")
        before = (attempt / "case/2/U").read_bytes()
        calls = len(runtime.calls)
        preview = service.continuation_preview(request)
        assert not preview["can_continue"]
        assert preview["reason_code"] == "missing_mesh_record"
        assert preview["next_action"] == "fresh_solve"
        assert preview["original_end_time_s"] == 2
        assert preview["observed_solver_time_s"] == 0.2
        assert "mesh" in preview["reason"]
        assert len(runtime.calls) == calls
        assert (attempt / "case/2/U").read_bytes() == before
    finally:
        service.close()
        workspace.close()


def test_present_wrong_digest_never_falls_back_to_another_record(tmp_path, form):
    workspace, service, run, original, _runtime = completed_service(tmp_path, form)
    try:
        request = forget_checkpoint(service, run, mesh_digest="0" * 64)
        preview = service.continuation_preview(request)
        assert not preview["can_continue"]
        assert preview["reason_code"] == "saved_data_mismatch"
        assert preview["next_action"] == "review_saved_files"
        assert not list(
            (tmp_path / original["active_attempt"]).glob("recovery-fields-*.json")
        )
    finally:
        service.close()
        workspace.close()


def test_no_saved_fields_gives_a_final_explanation_not_an_endless_recheck(
    tmp_path, form
):
    workspace, service, run, original, _runtime = completed_service(
        tmp_path, form, legacy=True
    )
    try:
        request = forget_checkpoint(service, run)
        case = tmp_path / original["active_attempt"] / "case"
        for name in ("1", "2"):
            shutil.rmtree(case / name)
        preview = service.continuation_preview(request)
        assert not preview["can_continue"]
        assert preview["reason_code"] == "no_saved_solution"
        assert preview["next_action"] == "fresh_solve"
        assert "0 s" in preview["reason"]
    finally:
        service.close()
        workspace.close()


def test_timeout_keeps_retry_available_without_claiming_saved_data_are_missing(
    tmp_path, form, monkeypatch
):
    workspace, service, run, _original, runtime = completed_service(tmp_path, form)
    try:

        def timeout(*args, **kwargs):
            raise TimeoutError("synthetic storage timeout")

        monkeypatch.setattr(service.queue, "_verify_mesh", timeout)
        calls = len(runtime.calls)
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert not preview["can_continue"] and preview["verification_pending"]
        assert preview["reason_code"] == "verification_timeout"
        assert preview["next_action"] == "retry"
        assert preview["original_end_time_s"] == 2
        assert len(runtime.calls) == calls
    finally:
        service.close()
        workspace.close()


def test_unsupported_saved_mesh_never_claims_it_can_continue(
    tmp_path, form, monkeypatch
):
    workspace, service, run, _original, runtime = completed_service(tmp_path, form)
    try:
        # Model a saved preset that is no longer admitted by the application.
        monkeypatch.setattr("shipcfd.gui.execution.SOLVE_MESH_PRESETS", {"extra-fine"})
        calls = len(runtime.calls)
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert not preview["can_continue"]
        assert preview["reason_code"] == "unsupported_mesh_settings"
        assert preview["next_action"] == "new_mesh"
        assert "Fine or Extra fine" in preview["reason"]
        assert len(runtime.calls) == calls
    finally:
        service.close()
        workspace.close()


def test_changed_accepted_mesh_requires_rebuilding_instead_of_an_impossible_fresh_start(
    tmp_path, form
):
    workspace, service, run, original, runtime = completed_service(tmp_path, form)
    try:
        points = (
            tmp_path / original["accepted_mesh"]["case"] / "constant/polyMesh/points"
        )
        points.write_bytes(points.read_bytes() + b"\n")
        calls = len(runtime.calls)
        preview = service.continuation_preview(
            {"run_id": run["run_id"], "input_sha256": run["input_sha256"]}
        )
        assert not preview["can_continue"]
        assert preview["reason_code"] == "accepted_mesh_changed"
        assert preview["next_action"] == "new_mesh"
        assert len(runtime.calls) == calls
    finally:
        service.close()
        workspace.close()
