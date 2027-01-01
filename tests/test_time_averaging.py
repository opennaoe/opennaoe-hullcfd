# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Independent physical-time identities for adaptive time-step histories."""

import math

import numpy as np
import pytest

from shipcfd.post import (
    PostProcessingError,
    _convergence_check,
    _time_moments,
    batch_means_ci,
    process_case,
)
from tests._synth_post import write_force_dat, write_motion_dat


@pytest.mark.parametrize("cluster", [False, True])
def test_linear_signal_mean_variance_and_drift_do_not_depend_on_sample_clustering(
    cluster,
):
    time = (
        np.r_[np.linspace(0, 6, 1201), np.linspace(6.1, 10, 100)]
        if cluster
        else np.linspace(0, 10, 1301)
    )
    result = _convergence_check(time, time, t_start=5)
    assert result[3] == pytest.approx(7.5, abs=1e-13)
    assert result[1] == pytest.approx(100 * (5 / math.sqrt(12)) / 7.5)
    assert result[2] == pytest.approx(100 * 2.5 / 7.5)
    assert result[-2:] == (5, 10)


def test_between_sample_boundary_is_interpolated_exactly():
    time = np.linspace(0, 10, 1000)
    mean, std = _time_moments(time, 2 * time + 3, 5.123, 9.987)
    assert mean == pytest.approx(2 * ((5.123 + 9.987) / 2) + 3)
    assert std == pytest.approx(2 * (9.987 - 5.123) / math.sqrt(12))


def test_equal_duration_batch_integrals_are_sampling_invariant():
    time = np.r_[np.linspace(0, 3, 900, endpoint=False), np.linspace(3, 10, 150)]
    result = batch_means_ci(time, time, n_batches=5)
    assert result.batch_means == pytest.approx([1, 3, 5, 7, 9])
    assert result.mean == pytest.approx(5)


def test_process_components_motion_and_provenance_use_the_same_time_estimator(tmp_path):
    time = np.r_[np.linspace(0.01, 6, 1201), np.linspace(6.1, 10, 100)]
    write_force_dat(tmp_path, time, -time)
    write_motion_dat(tmp_path, time, -0.01 * time, 0.1 * time)
    result = process_case(
        tmp_path,
        L_pp_used=2,
        S=5,
        U_inlet=2,
        rho_water=1000,
        nu_water=1e-6,
        com_z_initial=0,
        t_start=5.123,
    )
    mean = (5.123 + 10) / 2
    assert result.F_x_total_half == pytest.approx(-mean)
    assert result.R_T == pytest.approx(2 * mean)
    assert result.F_x_pressure_half == pytest.approx(-0.6 * mean)
    assert result.F_x_viscous_half == pytest.approx(-0.4 * mean)
    assert result.sinkage == pytest.approx(0.01 * mean)
    assert result.trim == pytest.approx(0.1 * mean)
    assert result.force_mean_bm == pytest.approx(-mean)
    assert result.averaging_method == "piecewise-linear physical-time integral/v1"
    assert result.averaging_duration_s == pytest.approx(10 - 5.123)
    assert result.time_step_min_s <= result.time_step_median_s <= result.time_step_max_s


def test_lts_sample_count_means_and_drift_are_unchanged(tmp_path):
    time = np.r_[np.linspace(0.01, 9, 1000), np.linspace(9.1, 10, 100)]
    write_force_dat(tmp_path, time, -time)
    result = process_case(
        tmp_path,
        L_pp_used=2,
        S=5,
        U_inlet=2,
        rho_water=1000,
        nu_water=1e-6,
        solver_mode="lts",
    )
    values = -time[time >= 8]
    assert result.F_x_total_half == pytest.approx(values.mean())
    expected = (
        100
        * abs((-time[(time >= 8) & (time < 9)]).mean() - (-time[time >= 9]).mean())
        / abs(values.mean())
    )
    assert result.force_drift_pct == pytest.approx(expected)
    assert "pseudo-iterations" in result.averaging_method
    assert math.isnan(result.averaging_duration_s)


@pytest.mark.parametrize(
    "time,signal",
    [([0, 1, 1], [1, 2, 3]), ([0, 2, 1], [1, 2, 3]), ([0, 1, 2], [1, float("nan"), 3])],
)
def test_invalid_time_histories_are_rejected(time, signal):
    with pytest.raises(PostProcessingError):
        batch_means_ci(np.asarray(time), np.asarray(signal))
