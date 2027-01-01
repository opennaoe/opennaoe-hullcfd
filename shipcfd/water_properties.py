# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Explicit water-property choices, with reproducible source metadata.

The water of the KCS model tests is a separate choice: its viscosity at
15 °C is not the value in the 2024 ITTC tables. Temperature-based
choices evaluate the models referenced by ITTC. No ITTC table is distributed.
"""

from __future__ import annotations

import math

VALIDATED_RHO = 999.1
VALIDATED_NU = 1.13902e-6
ITTC_CURRENT = "https://www.ittc.info/media/11764/75-02-01-03.pdf"
ITTC_LEGACY = "https://ittc.info/media/2017/75-02-01-03.pdf"
CORRELATION_SOURCE = "https://doi.org/10.5004/dwt.2010.1079"
IAPWS_VISCOSITY = "https://iapws.org/documents/release/viscosity.download"
GSW_SOURCE = "https://www.teos-10.org/pubs/gsw/html/gsw_rho_t_exact.html"
STANDARD_SALINITY_G_KG = 35.16504


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _fresh_dynamic_viscosity(temperature_k, density):
    """IAPWS R12-08 (2008), equations 10–12, outside the critical region.

    Independent implementation of the IAPWS equation; attribution and source
    are retained above and in each calculated run's provenance. IAPWS permits
    publication of the release in whole or part with attribution. The omitted
    critical enhancement is negligible in the GUI's 0–40 °C range (section 2.8).
    """
    theta, delta = temperature_k / 647.096, density / 322.0
    dilute = (
        100
        * math.sqrt(theta)
        / sum(
            h / theta**i for i, h in enumerate((1.67752, 2.20462, 0.6366564, -0.241605))
        )
    )
    terms = (
        (0, 0, 0.520094),
        (1, 0, 0.0850895),
        (2, 0, -1.08374),
        (3, 0, -0.289555),
        (0, 1, 0.222531),
        (1, 1, 0.999115),
        (2, 1, 1.88797),
        (3, 1, 1.26613),
        (5, 1, 0.120573),
        (0, 2, -0.281378),
        (1, 2, -0.906851),
        (2, 2, -0.772479),
        (3, 2, -0.489837),
        (4, 2, -0.257040),
        (0, 3, 0.161913),
        (1, 3, 0.257399),
        (0, 4, -0.0325372),
        (3, 4, 0.0698452),
        (4, 5, 0.00872102),
        (3, 6, -0.00435673),
        (5, 6, -0.000593264),
    )
    finite_density = math.exp(
        delta
        * sum(
            coefficient * (1 / theta - 1) ** i * (delta - 1) ** j
            for i, j, coefficient in terms
        )
    )
    return dilute * finite_density * 1e-6


def water_properties(water_type, temperature_c=15.0):
    """Return values and source for 0–40 °C at standard atmospheric pressure.

    GSW's exact Gibbs density uses IAPWS-09 for fresh water and IAPWS-08 for
    the saline part. Fresh viscosity uses IAPWS R12-08; sea viscosity uses
    Sharqawy et al. (2010), equation 22, with IAPWS fresh viscosity as in ITTC Rev03.
    """
    if not isinstance(water_type, str) or water_type not in {
        "validated-fresh-15",
        "fresh",
        "sea",
    }:
        raise ValueError(
            "Choose validated fresh water, fresh water, sea water or manual values"
        )
    if not _finite(temperature_c) or not 0 <= temperature_c <= 40:
        raise ValueError("Water temperature must be a finite number from 0 to 40 °C")
    t = float(temperature_c)
    common = {
        "schema": "shipcfd.water-properties/1",
        "water_type": water_type,
        "temperature_c": t,
        "pressure_pa": 101325.0,
    }
    if water_type == "validated-fresh-15":
        if t != 15:
            raise ValueError("The validated fresh-water settings are fixed at 15 °C")
        return {
            **common,
            "rho": VALIDATED_RHO,
            "nu": VALIDATED_NU,
            "salinity_g_kg": 0.0,
            "source": "Validated KCS settings; legacy ITTC 15 °C fresh water",
            "source_urls": [ITTC_LEGACY],
            "method": "Historical validation water properties. Kinematic viscosity matches ITTC 7.5-02-01-03 Rev00 (1999), Table 3",
            "approximation": False,
            "note": "Preserves the validated settings. These are not the slightly different Rev03 (2024) table values.",
        }
    import gsw  # its own licence; LICENSING.md has the additional permission to combine it with this program

    salinity = STANDARD_SALINITY_G_KG if water_type == "sea" else 0.0
    # p is sea pressure in dbar: zero means absolute pressure 101325 Pa.
    rho = float(gsw.rho_t_exact(salinity, t, 0.0))
    if water_type == "fresh":
        mu = _fresh_dynamic_viscosity(t + 273.15, rho)
        viscosity_method = (
            "IAPWS R12-08 (2008), equations 10–12; critical enhancement omitted"
        )
    else:
        s = salinity / 1000  # Eq. 22 uses kg/kg rather than g/kg.
        mu_fresh = _fresh_dynamic_viscosity(
            t + 273.15, float(gsw.rho_t_exact(0.0, t, 0.0))
        )
        a = 1.541 + 1.998e-2 * t - 9.52e-5 * t * t
        b = 7.974 - 7.561e-2 * t + 4.724e-4 * t * t
        mu = mu_fresh * (1 + a * s + b * s * s)
        viscosity_method = (
            "Sharqawy et al. (2010), equation 22 with IAPWS R12-08 fresh viscosity, "
            "as described by ITTC Rev03; B quadratic coefficient 4.724e-4 "
            "from the primary Sharqawy equation"
        )
    return {
        **common,
        "rho": rho,
        "nu": mu / rho,
        "salinity_g_kg": salinity,
        "source": "Calculated using ITTC 7.5-02-01-03 Rev03 (2024)-referenced methods",
        "source_urls": [ITTC_CURRENT, GSW_SOURCE, IAPWS_VISCOSITY, CORRELATION_SOURCE],
        "method": f"GSW {gsw.__version__} rho_t_exact at 0 dbar; {viscosity_method}; nu=mu/rho",
        "approximation": False,
        "note": "Calculated from the cited models, rather than interpolated from printed tables. Fresh density uses GSW's IAPWS-09 Gibbs equation; ITTC's printed fresh-water table used NIST/IAPWS-95. Sea pressure is correctly zero dbar at one atmosphere; calculated sea densities differ slightly from the printed ITTC table. For benchmark parity use the recorded tank values.",
    }


def water_properties_from_input(data):
    """Validate the displayed values against their chosen source before sealing."""
    kind = data.get("water_type", "manual")
    if kind == "manual":
        if (
            "water_temperature_c" in data
            and data["water_temperature_c"] is not None
            and not _finite(data["water_temperature_c"])
        ):
            raise ValueError("Water temperature must be finite when supplied")
        return {
            "schema": "shipcfd.water-properties/1",
            "water_type": "manual",
            "temperature_c": data.get("water_temperature_c"),
            "rho": data["rho"],
            "nu": data["nu"],
            "source": "User-supplied water properties",
            "source_urls": [],
            "method": "Explicit input; no automatic source attribution",
            "approximation": False,
        }
    properties = water_properties(kind, data.get("water_temperature_c", 15.0))
    for field in ("rho", "nu"):
        if not _finite(data[field]) or not math.isclose(
            data[field], properties[field], rel_tol=1e-10, abs_tol=0
        ):
            raise ValueError(
                "Water values do not match the selected source. Refresh the values "
                "or choose manual water properties."
            )
    return properties
