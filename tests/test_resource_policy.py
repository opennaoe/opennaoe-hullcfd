# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Portable resource planning: explicit synthetic hosts, not workstation tests."""

import base64
import dataclasses
import json
import threading

import pytest

from shipcfd.gui.workspace import config_from_input
from shipcfd.resource_policy import (
    GIB,
    HOST_ENV,
    execution_resources,
    recommended_wsl,
    windows_resources,
)
from shipcfd.run_record import load_run_record
from tests.test_gui_case_versions import saved_mesh
from tests.test_local_gui import request

pytest_plugins = ("tests.test_local_gui", "tests.test_native_runtime")


def encoded(**values):
    profile = {"schema": "shipcfd.windows-resources/1", "captured_utc": "2026-10-30T10:00:00+00:00", **values}
    return {HOST_ENV: base64.b64encode(json.dumps(profile).encode()).decode()}


@pytest.mark.parametrize("ram,memory,swap", [(8, 4, 4), (16, 12, 4), (31.5, 23, 8), (32, 24, 8), (64, 48, 16), (128, 96, 16)])
def test_wsl_policy_spans_small_laptops_and_large_workstations(ram, memory, swap):
    plan = recommended_wsl(int(ram * GIB))
    assert plan["memory_gib"] == memory and plan["swap_gib"] == swap
    assert plan["memory_gib"] + plan["windows_reserve_gib"] <= ram


def test_host_metadata_is_bounded_numeric_and_separate_from_linux():
    host = windows_resources(encoded(installed_memory_bytes=int(31.5 * GIB), free_memory_bytes=12 * GIB, physical_cores=8, logical_processors=16))
    assert host["installed_memory_bytes"] == int(31.5 * GIB)
    assert host["source"] == "Windows CIM"
    result = execution_resources({"physical_cores_available": 16}, {"memory_total_bytes": 16 * GIB, "memory_available_bytes": 15 * GIB}, host=host)
    assert result["physical_cores_available"] == 8
    assert result["default_processes"] == 6
    assert result["windows_host"]["installed_memory_bytes"] != result["memory_total_bytes"]
    assert result["recommended_wsl"]["memory_gib"] == 23


@pytest.mark.parametrize("values", [{"installed_memory_bytes": True}, {"installed_memory_bytes": -1}, {"physical_cores": 8, "logical_processors": 4}, {"captured_utc": "not-a-time"}, {"installed_memory_bytes": GIB, "free_memory_bytes": 2 * GIB}])
def test_invalid_host_claims_do_not_create_execution_authority(values):
    assert windows_resources(encoded(**values)) is None
    assert windows_resources({HOST_ENV: "bad"}) is None
    assert windows_resources({HOST_ENV: "a" * 16385}) is None


def test_memory_count_is_monotonic_and_never_exceeds_cpu_quota():
    counts = [execution_resources({"physical_cores_available": 64}, {"memory_total_bytes": 64 * GIB, "memory_available_bytes": free * GIB})["default_processes"] for free in [1, 4, 8, 16, 32, 60]]
    assert counts == sorted(counts)
    assert counts[0] == 1 and counts[-1] <= 64
    assert execution_resources({"physical_cores_available": 2}, {"memory_total_bytes": 64 * GIB, "memory_available_bytes": 60 * GIB})["default_processes"] == 2
    assert execution_resources({"physical_cores_available": 64}, {})["default_processes"] == 1


def test_missing_and_zero_swap_have_distinct_meanings():
    host = windows_resources(encoded(installed_memory_bytes=32 * GIB, configured_wsl_swap_bytes=0))
    info = execution_resources({"physical_cores_available": 8}, {"linux_swap_total_bytes": 0, "memory_available_bytes": 10 * GIB}, host=host)
    assert not info.get("allocation_restart_required")
    assert windows_resources({}) is None


def test_selected_allocation_must_be_active_before_execution():
    host = windows_resources(encoded(installed_memory_bytes=int(31.5 * GIB), configured_wsl_memory_bytes=23 * GIB, configured_wsl_swap_bytes=8 * GIB))
    cpu = {"physical_cores_available": 8}
    old = {"linux_memory_total_bytes": int(15.4 * GIB), "linux_swap_total_bytes": 4 * GIB, "memory_total_bytes": int(15.4 * GIB), "memory_available_bytes": 14 * GIB}
    info = execution_resources(cpu, old, host=host)
    assert info["allocation_restart_required"] and "no CFD was started" in info["execution_block"]
    applied = {**old, "linux_memory_total_bytes": int(22.4 * GIB), "linux_swap_total_bytes": 8 * GIB, "memory_total_bytes": int(22.4 * GIB), "memory_available_bytes": 21 * GIB}
    info = execution_resources(cpu, applied, host=host)
    assert not info["execution_block"] and info["default_processes"] == 8


def test_low_headroom_does_not_launch_a_new_stage():
    info = execution_resources({"physical_cores_available": 8}, {"memory_total_bytes": 16 * GIB, "memory_available_bytes": 100 * 1024**2})
    assert info["execution_block"] and info["default_processes"] == 1


def test_automatic_count_is_resolved_once_and_old_manual_inputs_are_preserved(form, workspace, monkeypatch):
    monkeypatch.setattr("shipcfd.gui.workspace.available_resources", lambda: {"default_processes": 2})
    automatic = {**form, "n_cores": 8, "process_mode": "automatic"}
    payload = request(automatic)
    prepared = workspace.prepare(payload)
    record = load_run_record(workspace.path / prepared["runs"][0]["record"])
    assert record.spec.n_cores == 2
    monkeypatch.setattr("shipcfd.gui.workspace.available_resources", lambda: {"default_processes": 4})
    assert workspace.prepare(payload) == prepared
    _, config = config_from_input({**form, "n_cores": 8})
    assert config["solver"]["n_cores"] == 8


def test_runtime_checks_fresh_resources_without_changing_frozen_decomposition(native, stage, monkeypatch):
    from shipcfd.local_jobs import StageResult
    monkeypatch.setattr("shipcfd.native_runtime.refresh_resources", lambda *a, **k: {"execution_block": "Synthetic resource check: allocation restart required"})
    monkeypatch.setattr("shipcfd.native_runtime.guarded", lambda *a, **k: pytest.fail("No CFD process should start"))
    result = native(dataclasses.replace(stage, n_cores=8), threading.Event())
    assert isinstance(result, StageResult) and result.returncode == 125
    assert result.resource_blocked_before_launch and not result.retry_allowed and stage.n_cores == 1


@pytest.fixture
def automatic_saved_mesh(form, workspace, monkeypatch):
    form.update(process_mode="automatic", n_cores=8)
    monkeypatch.setattr("shipcfd.gui.workspace.available_resources", lambda: {"default_processes": 1})
    yield from saved_mesh.__wrapped__(form, workspace)


def test_solver_setting_changes_keep_actual_saved_count_instead_of_reselecting(automatic_saved_mesh, workspace, monkeypatch):
    import uuid
    service, source, _, _ = automatic_saved_mesh
    monkeypatch.setattr("shipcfd.gui.workspace.available_resources", lambda: {"default_processes": 4})
    result = service.solver_settings({"run_id": source["run_id"], "input_sha256": source["input_sha256"], "expected_revision": workspace.current, "request_id": uuid.uuid4().hex, "end_time": 4, "write_interval": 1, "mode": "update_current"})
    record = load_run_record(workspace.path / result["runs"][0]["record"])
    assert record.spec.n_cores == 1
    assert service.queue.get(record.data["run_id"])["accepted_mesh"]


def test_preparation_uses_its_runtime_resource_provider(form, workspace):
    workspace.resource_provider = lambda: {"default_processes": 3}
    prepared = workspace.prepare(request({**form, "process_mode": "automatic", "n_cores": 8}))
    assert load_run_record(workspace.path / prepared["runs"][0]["record"]).spec.n_cores == 3


def test_workplace_failure_changes_fresh_solve_and_respects_saved_fields():
    from shipcfd.resource_policy import stage_resources

    start = int(9.89 * GIB)
    resources = execution_resources({"physical_cores_available": 4},
                                    {"memory_total_bytes": int(10.70 * GIB), "memory_available_bytes": start})
    assert resources["default_processes"] == 4
    prior = {"workers": 4, "available_bytes": start}
    # This mesh size is synthetic.
    plan = stage_resources(resources, "solve", 120_000, 4, prior=prior)
    assert plan["workers"] == 2 and not plan["execution_block"]
    assert stage_resources(resources, "solve", None, 4, prior=prior, checkpoint_workers=4)["execution_block"]
    assert stage_resources(resources, "solve", None, 4, prior=prior, automatic=False)["execution_block"]
    assert stage_resources(resources, "solve", None, 1, prior=dict(prior, workers=1))["execution_block"]
    larger = execution_resources({"physical_cores_available": 4}, {"memory_available_bytes": 18 * GIB})
    assert stage_resources(larger, "solve", 120_000, 4, prior=prior)["workers"] == 4
    assert stage_resources(resources, "solve", 4_000_000, 4)["workers"] < 4
    assert stage_resources(resources, "mesh", 30_000_000, 4)["warning"]


def test_same_mesh_memory_evidence_requires_failed_solver_and_observed_pressure(tmp_path):
    from shipcfd.resources import memory_failure

    case = tmp_path / "case"
    case.mkdir()
    (case / "log.interFoam").write_text("mpirun noticed that process rank 3 exited on signal 9 (Killed).")
    entry = {"log": "log.interFoam", "argv": ["mpirun", "-np", "4", "interFoam", "-parallel"],
             "returncode": 137, "kernel_oom_before": {"oom_kill": 2}, "kernel_oom_after": {"oom_kill": 2},
             "resource_observations": {"start": {"memory_available_bytes": int(9.89 * GIB)}}}
    def write(**changes):
        (tmp_path / "native-result.json").write_text(json.dumps({"commands": [{**entry, **changes}]}))
    write()
    assert memory_failure(tmp_path, "solve") is None
    write(kernel_oom_after={"oom_kill": 3})
    assert memory_failure(tmp_path, "solve")["workers"] == 4
    assert memory_failure(tmp_path, "mesh") is None
    write(kernel_oom_after={"oom_kill": 3}, supervisor_stop_reason="timeout")
    assert memory_failure(tmp_path, "solve") is None


def test_queue_reuses_accepted_layout_and_legacy_failure_on_fresh_solve(workspace, form):
    from shipcfd.local_jobs import LocalJobs, StageResult
    from shipcfd.clean_case import MESH_RECONSTRUCTION_RECORD
    from shipcfd.run_record import _sha

    resource = {"physical_cores_available": 4, "default_processes": 4,
                "headroom_reserve_bytes": GIB, "execution_block": "", "memory_available_bytes": 32 * GIB}
    workspace.resource_provider = lambda: resource
    run = workspace.prepare(request({**form, "process_mode": "automatic", "n_cores": 4}))["runs"][0]
    calls = []
    def runner(ctx, _):
        calls.append(ctx)
        if ctx.phase == "mesh":
            (ctx.case_dir / "log.checkMesh").write_text("Mesh stats\n    cells: 1728\nMesh OK.\nEnd\n")
            (ctx.case_dir / MESH_RECONSTRUCTION_RECORD).write_text("succeeded\n")
            return StageResult(0, True, mesh_checks_passed=True)
        if len(calls) == 2:
            (ctx.case_dir / "log.interFoam").write_text("process rank 3 exited on signal 9 (Killed).")
            entry = {"log": "log.interFoam", "argv": ["mpirun", "-np", "4", "interFoam"], "returncode": 137,
                     "kernel_oom_observed": True, "resource_observations": {"start": {
                         "memory_available_bytes": resource["memory_available_bytes"]}}}
            (ctx.attempt_dir / "native-result.json").write_text(json.dumps({"commands": [entry]}))
            return StageResult(137, True, retry_allowed=False)
        return StageResult(0, True, normal_end_reached=True)
    with LocalJobs(workspace.path, runner, runner_identity="stage-resource-fixture") as queue:
        queue.submit(workspace.path / run["record"], expected_sha256=run["input_sha256"], key="mesh")
        first = queue.run_next()
        source = workspace.path / first["accepted_mesh"]["case"]
        original = {p.relative_to(source): _sha(p) for p in source.rglob("*") if p.is_file()}
        resource.update(memory_available_bytes=int(9.89 * GIB))
        # The first two attempts simulate a case left by the earlier fixed-layout version.
        queue.start_solve(run["run_id"], expected_sha256=run["input_sha256"], key="first")
        assert queue.run_next()["outcome"] == "failed"
        queue.resource_provider = lambda: resource
        queue.automatic_resources = workspace.automatic_resources
        queue.retry(run["run_id"], expected_sha256=run["input_sha256"], key="retry")
        queue.start_solve(run["run_id"], expected_sha256=run["input_sha256"], key="solve")
        assert queue.run_next()["outcome"] == "completed"
        assert [ctx.n_cores for ctx in calls] == [4, 4, 2]
        plan = calls[-1].resource_plan
        assert plan["repartition"] and not plan["needs_global_copy"] and plan["cells"] == 1728
        assert "numberOfSubdomains 2;" in (calls[-1].case_dir / "system/decomposeParDict").read_text()
        assert {p.relative_to(source): _sha(p) for p in source.rglob("*") if p.is_file()} == original


def test_higher_configured_limit_after_windows_restart_uses_actual_linux_budget(tmp_path):
    from shipcfd.resources import _host_for_boot

    env = encoded(installed_memory_bytes=32 * GIB, configured_wsl_memory_bytes=30 * GIB,
                  wsl_config_written_unix=100, source="Windows memory API")
    memory = {"linux_memory_total_bytes": 18 * GIB, "memory_available_bytes": 15 * GIB}
    (tmp_path / "stat").write_text("btime 200\n")
    host = _host_for_boot(env, tmp_path)
    assert host["source"] == "Windows memory API"
    assert not execution_resources({"physical_cores_available": 4}, memory, host=host)["execution_block"]
    (tmp_path / "stat").write_text("btime 50\n")
    assert execution_resources({"physical_cores_available": 4}, memory, host=_host_for_boot(env, tmp_path))["allocation_restart_required"]


def test_windows_memory_review_requires_the_local_session_and_explicit_host_receipt(service, monkeypatch, capsys):
    from tests.test_local_gui import authorized, http
    import os

    token = "1" * 32
    monkeypatch.setenv("SHIPCFD_WSL_MEMORY_REVIEW", token)
    # Register the initial value with pytest so a host receipt cannot leak into later tests.
    monkeypatch.setenv("SHIPCFD_WSL_MEMORY_PENDING", "0")
    monkeypatch.setattr(service.execution.runtime, "environment", {}, raising=False)
    def post(endpoint, payload, authenticated=True):
        return http(service, "/api/v1/" + endpoint, method="POST", body=json.dumps(payload),
                    headers=authorized(service) if authenticated else {"Content-Type": "application/json"})[0]
    assert post("review-wsl-memory", {}, False) in (401, 403)
    assert post("review-wsl-memory", {"memory": 48}) == 422
    assert post("review-wsl-memory", {}) == 200
    assert "OPENNAOE_REVIEW_MEMORY=" + token in capsys.readouterr().out
    assert post("wsl-memory-applied", {"token": "2" * 32}) == 422
    assert os.environ["SHIPCFD_WSL_MEMORY_PENDING"] == "0"
    assert post("wsl-memory-applied", {"token": token}) == 200
    assert service.execution.runtime.environment["SHIPCFD_WSL_MEMORY_PENDING"] == "1"
