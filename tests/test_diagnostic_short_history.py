# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Short diagnostic arithmetic and exported provenance on a rectangular barge."""

import json
import math

import numpy as np
import pytest

from shipcfd.execution_results import analyse_execution, capture_execution
from shipcfd.post import PostProcessingError, process_case
from shipcfd.run_record import RunRecordError
from tests._synth_post import write_force_dat

pytest_plugins = ("tests.test_execution_results",)
KW = {"L_pp_used": 2, "S": 5, "U_inlet": 2, "rho_water": 1000, "nu_water": 1e-6}


@pytest.mark.parametrize("samples", [2, 10, 137])
def test_short_diagnostic_mean_keeps_physical_arithmetic_without_acceptance(tmp_path, samples):
    times = np.arange(1, samples + 1) * .002
    write_force_dat(tmp_path, times, np.full(samples, -50.0))
    with pytest.raises(PostProcessingError, match="averaging window has"):
        process_case(tmp_path, **KW)
    result = process_case(tmp_path, diagnostic=True, **KW)
    assert result.R_T == pytest.approx(100)
    assert result.C_T == pytest.approx(.01)
    assert result.C_P + result.C_V == pytest.approx(result.C_T)
    assert not result.converged_force and not result.converged and not result.converged_stat
    assert math.isnan(result.force_ci95) and math.isnan(result.C_T_ci95)
    assert result.n_samples_force < 100
    assert any("diagnostic" in note.lower() for note in result.notes)


def test_one_sample_cannot_establish_a_physical_time_average(tmp_path):
    write_force_dat(tmp_path, np.array([.002]), np.array([-50.0]))
    with pytest.raises(PostProcessingError):
        process_case(tmp_path, diagnostic=True, **KW)


@pytest.mark.parametrize("outcome", ["cancelled", "completed"])
def test_short_diagnostic_exports_remain_labelled_and_have_null_ci(executed, outcome):
    record, project, state = executed
    state["outcome"] = outcome
    case = project / state["active_attempt"] / "case"
    times = np.arange(1, 138) * .002
    write_force_dat(case, times, np.full(len(times), -50.0))
    execution = capture_execution(project, state)
    with pytest.raises((RunRecordError, PostProcessingError)):
        analyse_execution(record, execution.name)
    analysis = analyse_execution(record, execution.name, diagnostic=True)
    data = json.loads((analysis / "summary.json").read_text())
    assert data["diagnostic"] is True and data["post"]["n_samples_force"] == 69
    assert data["post"]["R_T"] == pytest.approx(100)
    assert data["post"]["C_T_ci95"] is None and data["post"]["converged"] is False
    assert "Diagnostic analysis" in (analysis / "report.html").read_text()
    assert "True" in (analysis / "history.csv").read_text()
