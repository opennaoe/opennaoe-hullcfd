# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The calculation methods of the application.

Quick estimate uses steady single-phase flow below the still waterplane and empirical
corrections. Time-domain simulation resolves water and air in physical time. A project,
draft or case that names no method was saved by version 1.0.x, which had the second only.
"""

from __future__ import annotations

QUICK_ESTIMATE = "quick_estimate"
TIME_DOMAIN = "time_domain"

# In the order of the Method page.
METHODS = (QUICK_ESTIMATE, TIME_DOMAIN)
NAMES = {
    QUICK_ESTIMATE: "Quick estimate",
    TIME_DOMAIN: "Time-domain simulation",
}
DEFAULT = TIME_DOMAIN


def checked(value) -> str:
    """A method named in an input, or the default where the input names none."""
    if value is None:
        return DEFAULT
    if not isinstance(value, str) or value not in METHODS:
        raise ValueError("method: choose " + ", ".join(METHODS))
    return value
