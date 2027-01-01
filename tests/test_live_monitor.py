# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Actual solverInfo format, incomplete appends and authenticated snapshots."""

import json

import pytest

from shipcfd.gui.monitor import residual_history
from tests.test_local_gui import authorized, http, request

pytest_plugins = ("tests.test_local_gui",)
HEADER = "# Solver information\n# Time k_solver k_initial k_final k_iters k_converged omega_solver omega_initial omega_final omega_iters omega_converged p_rgh_solver p_rgh_initial p_rgh_final p_rgh_iters p_rgh_converged\n"


def row(time, k=".03", p=".002"):
    return f"{time} smoothSolver {k} 1e-8 2 true smoothSolver .01 2e-9 2 true GAMG {p} 3e-8 6 true\n"


def write(case, segment="0", text=None):
    path = case / "postProcessing/solverInfo" / segment / "solverInfo.dat"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HEADER + (row(.05) + row(.1) if text is None else text))
    return path


def test_residual_columns_are_named_not_assumed_to_be_in_pressure_first_order(tmp_path):
    path = write(tmp_path)
    before = path.read_bytes()
    result = residual_history(tmp_path)
    assert result["time_s"] == [.05, .1]
    assert [s["name"] for s in result["series"]] == ["p_rgh", "k", "omega"]
    assert result["series"][0]["initial"] == [.002, .002]
    assert result["series"][1]["final"] == [1e-8, 1e-8]
    assert path.read_bytes() == before


def test_continuation_uses_the_latest_segment_without_joining_old_time_histories(tmp_path):
    write(tmp_path, "0", row(.05) + row(.1))
    write(tmp_path, "0.25", row(.3))
    data = residual_history(tmp_path)
    assert data["time_s"] == [.3]
    assert data["source"] == "postProcessing/solverInfo/0.25/solverInfo.dat"


def test_partial_lines_and_bad_rows_are_not_reported_as_completed_timesteps(tmp_path):
    write(tmp_path, text=row(.05) + row(.1, k="nan") + row(.15, p="-1") + row(.2) + "0.25 smoothSolver .1")
    assert residual_history(tmp_path)["time_s"] == [.05, .2]


def test_zero_residuals_remain_zero_and_duplicate_time_uses_latest_completed_row(tmp_path):
    write(tmp_path, text=row(.1) + row(.1, p="0"))
    data = residual_history(tmp_path)
    assert data["time_s"] == [.1]
    assert data["series"][0]["initial"] == [0]


def test_tail_is_bounded_and_a_separate_header_read_preserves_column_meaning(tmp_path, monkeypatch):
    write(tmp_path, text="".join(row(i / 100) for i in range(1000)))
    monkeypatch.setattr("shipcfd.gui.monitor.MAX_BYTES", 1024)
    result = residual_history(tmp_path)
    assert result["time_s"][-1] == 9.99 and 0 < len(result["time_s"]) < 30


def test_linked_or_ambiguous_residual_headers_are_rejected(tmp_path):
    path = write(tmp_path)
    path.write_text(HEADER.replace("k_final", "k_initial") + row(.1))
    with pytest.raises(ValueError, match="column header"):
        residual_history(tmp_path)
    path.unlink()
    other = tmp_path / "elsewhere"
    other.write_text(HEADER + row(.1))
    path.symlink_to(other)
    with pytest.raises(ValueError):
        residual_history(tmp_path)


def test_missing_output_waits_without_inventing_samples(tmp_path):
    assert residual_history(tmp_path)["time_s"] == []
    write(tmp_path, text="")
    assert residual_history(tmp_path)["time_s"] == []


def test_authenticated_history_carries_residuals_even_before_first_force_write(service, form, monkeypatch):
    run = service.workspace.prepare(request(form))["runs"][0]
    attempt = "monitor-attempt"
    case = service.workspace.path / attempt / "case"
    write(case)
    monkeypatch.setattr(service.execution.queue, "get", lambda _: {
        "phase": "solve", "status": "running", "active_attempt": attempt,
    })
    url = "/api/v1/history?run_id=" + run["run_id"]
    assert http(service, url)[0] in (401, 403)
    code, _, raw = http(service, url, headers=authorized(service))
    assert code == 200
    result = json.loads(raw)
    assert result["Fx_full_N"] == [] and result["residuals"]["time_s"] == [.05, .1]
    assert result["run_id"] == run["run_id"] and result["attempt"] == attempt


def test_corrupt_residuals_do_not_hide_available_force_samples(service, form, monkeypatch):
    run = service.workspace.prepare(request(form))["runs"][0]
    case = service.workspace.path / "monitor-attempt/case"
    path = write(case)
    path.write_text("# corrupt header\n")
    force = case / "postProcessing/forces/0/force.dat"
    force.parent.mkdir(parents=True)
    force.write_text("0.1 (2 0 0) (1 0 0) (1 0 0)\n")
    monkeypatch.setattr(service.execution.queue, "get", lambda _: {
        "phase": "solve", "status": "running", "active_attempt": "monitor-attempt",
    })
    data = service.execution.results.history(run["run_id"])
    assert data["Fx_full_N"] == [4] and not data["residuals"]["time_s"]
    assert "unavailable" in data["residuals"]["label"]


@pytest.mark.parametrize("status", ["running", "stop_requested", "finished", "recovery_required"])
def test_existing_short_histories_remain_visible_after_stop_or_reopen(service, form, monkeypatch, status):
    run = service.workspace.prepare(request(form))["runs"][0]
    case = service.workspace.path / "saved-attempt/case"
    path = case / "postProcessing/forces/0/force.dat"
    path.parent.mkdir(parents=True)
    path.write_text("0.000001 (-3 0 0) (-2 0 0) (-1 0 0)\n0.000002 (-9")
    before = path.read_bytes()
    monkeypatch.setattr(service.execution.queue, "get", lambda _: {
        "phase": "solve", "status": status, "outcome": "cancelled" if status == "finished" else None,
        "active_attempt": "saved-attempt",
    })
    data = service.execution.results.history(run["run_id"])
    assert data["time_s"] == [.000001]
    assert data["Fx_full_N"] == [-6]
    assert data["Fx_pressure_full_N"] == [-4] and data["Fx_viscous_full_N"] == [-2]
    assert data["normalization"]["area"] > 0 and data["normalization"]["speed"] > 0
    assert data["solver_status"] == status and path.read_bytes() == before


def test_older_log_supplies_residuals_without_new_solver_info_or_a_fresh_run(tmp_path):
    path = tmp_path / "log.interFoam"
    complete = """Time = 0.000001
smoothSolver: Solving for k, Initial residual = 0.3, Final residual = 0.01, No Iterations 2
GAMG: Solving for p_rgh, Initial residual = 0.2, Final residual = 0.02, No Iterations 3
GAMG: Solving for p_rgh, Initial residual = 0.1, Final residual = 0, No Iterations 3
ExecutionTime = 1 s  ClockTime = 1 s
Time = 0.000002
GAMG: Solving for p_rgh, Initial residual = 0.9, Final residual = 0.8, No Iterations 3
"""
    path.write_text(complete)
    data = residual_history(tmp_path)
    assert data["source"] == "log.interFoam" and data["time_s"] == [.000001]
    pressure = next(row for row in data["series"] if row["name"] == "p_rgh")
    assert pressure["initial"] == [.2] and pressure["final"] == [0]
    assert path.read_text() == complete
    write(tmp_path, text="")
    assert residual_history(tmp_path)["source"] == "log.interFoam"


def test_log_tail_never_promotes_partial_or_invalid_steps(tmp_path, monkeypatch):
    path = tmp_path / "log.interFoam"
    path.write_text("Time = --\nSolving for k, Initial residual = e, Final residual = 0, No Iterations 1\nExecutionTime = 1 s\nTime = 2\nSolving for k, Initial residual = 0.2, Final residual = 0.01, No Iterations 1\nExecutionTime = 3 s\nTime = 3\nSolving for k, Initial residual = 0.1, Final residual = 0, No Iterations 1\nExecutionTime = 4")
    assert residual_history(tmp_path)["time_s"] == [2]
    monkeypatch.setattr("shipcfd.gui.monitor.MAX_BYTES", 120)
    assert residual_history(tmp_path)["time_s"] == []
