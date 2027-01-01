# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Independent published reference points and source/input boundary checks."""

from itertools import pairwise

import pytest

from shipcfd.water_properties import (
    _fresh_dynamic_viscosity,
    water_properties,
    water_properties_from_input,
)


def test_validated_constants_do_not_silently_switch_to_current_ittc():
    legacy = water_properties("validated-fresh-15", 15)
    current = water_properties("fresh", 15)
    assert (legacy["rho"], legacy["nu"]) == (999.1, 1.13902e-6)
    # ITTC Rev03 Table 1, one published check point (not a redistributed table).
    assert current["rho"] == pytest.approx(999.1026, abs=0.00005)
    assert current["nu"] == pytest.approx(1.1386e-6, abs=0.00005e-6)
    assert legacy["nu"] != current["nu"]


@pytest.mark.parametrize("rho,expected", [(998, 889.735100), (1200, 1437.649467)])
def test_iapws_independent_program_verification_points(rho, expected):
    # IAPWS R12-08 Table4 permits attributed reproduction: µ is in µPa·s.
    assert _fresh_dynamic_viscosity(298.15, rho) * 1e6 == pytest.approx(
        expected, abs=0.000001
    )


def test_seawater_uses_absolute_salinity_and_sea_pressure_zero():
    import gsw

    value = water_properties("sea", 15)
    assert value["salinity_g_kg"] == 35.16504
    assert value["pressure_pa"] == 101325
    assert value["rho"] == float(gsw.rho_t_exact(35.16504, 15, 0))
    assert value["rho"] != float(gsw.rho_t_exact(35.16504, 15, 10.1325))
    assert value["rho"] > water_properties("fresh", 15)["rho"]
    assert value["nu"] > water_properties("fresh", 15)["nu"]


@pytest.mark.parametrize("kind", ["fresh", "sea"])
def test_temperature_calculations_use_consistent_units_and_decrease_viscosity(kind):
    samples = [water_properties(kind, t) for t in [0, 10, 20, 30, 40]]
    assert all(990 < row["rho"] < 1035 for row in samples)
    assert all(5e-7 < row["nu"] < 2e-6 for row in samples)
    assert all(a["nu"] > b["nu"] for a, b in pairwise(samples))


@pytest.mark.parametrize(
    "temperature", [-0.1, 40.1, float("nan"), float("inf"), True, "15", 10**400]
)
def test_rejects_out_of_range_or_malformed_temperature(temperature):
    with pytest.raises(ValueError, match="temperature"):
        water_properties("fresh", temperature)


@pytest.mark.parametrize("kind", ["unknown", {}, None])
def test_rejects_unknown_water_source(kind):
    with pytest.raises(ValueError, match="Choose"):
        water_properties(kind)


def test_temperature_choice_must_match_frozen_values():
    fresh = water_properties("fresh", 22.5)
    form = {
        "water_type": "fresh",
        "water_temperature_c": 22.5,
        "rho": fresh["rho"],
        "nu": fresh["nu"],
    }
    assert water_properties_from_input(form) == fresh
    form["nu"] *= 1.001
    with pytest.raises(ValueError, match="do not match"):
        water_properties_from_input(form)
