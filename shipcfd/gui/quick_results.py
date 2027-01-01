# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Read completed local Quick analyses without reinterpreting a 1.x force record.

The numerical pipeline owns the settlement test and the empirical terms. These
checks bind its saved result to the case and check units and component identities.
Only unscaled, full-precision coefficients cross this boundary.
"""

from __future__ import annotations

import math

from shipcfd import methods
from shipcfd.gui.workspace import InputError, _finite, _identifier
from shipcfd.post import _ittc57
from shipcfd.quick_estimate import RECIPE_ID, RESULT_SCHEMA

VISCOUS = ("C_V", "C_shear", "C_viscous_pressure")
EMPIRICAL = ("C_W", "C_B", "C_TR")


def _require(ok, name):
    if not ok:
        raise InputError(f"Cannot use this Quick estimate. Check {name}.")


def _number(source, key, *, positive=False):
    value = source.get(key)
    _require(_finite(value) and (not positive or value > 0), key)
    return value


def _same(x, y, name):
    _require(math.isclose(x, y, rel_tol=1e-8, abs_tol=1e-14), name)


def _balance(total, pressure, shear):
    # The force file prints the three columns independently. Allow their
    # rounding, including at an iteration where the components nearly cancel.
    scale = max(abs(total), abs(pressure), abs(shear))
    _require(abs(total - (pressure + shear)) <= 2e-5 * scale, "the viscous force sum")


def _whole(source, name):
    value = _number(source, name, positive=True)
    # The OpenFOAM trace and the window endpoints are stored as floats.
    _require(value == int(value), name)
    return int(value)


def _section(source, name):
    section = source.get(name)
    _require(isinstance(section, dict), name)
    return section


def present(run, summary):
    """Project a versioned direct result for the GUI, never change the saved JSON."""
    if run.get("method") != methods.QUICK_ESTIMATE:
        return summary
    _require(isinstance(summary, dict), "the result summary")
    q = _section(summary, "quick_estimate")
    _require(
        q.get("schema") == RESULT_SCHEMA
        and q.get("method") == methods.QUICK_ESTIMATE
        and q.get("recipe_id") == run.get("recipe_id") == RECIPE_ID,
        "the saved method and recipe",
    )
    _require(
        q.get("prepared_hull_sha256") == run.get("prepared_hull_sha256")
        and bool(run.get("prepared_hull_sha256")),
        "the prepared hull",
    )
    conditions = q.get("conditions")
    _require(
        isinstance(conditions, list)
        and all(
            isinstance(c, dict)
            and c.get("level") in ("blocking", "correction", "caution")
            and isinstance(c.get("text"), str)
            for c in conditions
        ),
        "the estimate conditions",
    )
    blocked = [c["text"] for c in conditions if c["level"] == "blocking"]
    if blocked:
        raise InputError("No Quick estimate. " + " ".join(blocked))
    _require(q.get("status") == "estimate", "the estimate status")
    solve, ident, norm = (
        _section(q, "solve"),
        _section(q, "identity"),
        _section(summary, "normalization"),
    )
    for key in ("U", "Fn"):
        _same(_number(ident, key), _number(summary, key), key)
    for key, field in (
        ("S", "area"),
        ("L_pp", "length"),
        ("rho_water", "rho"),
        ("nu_water", "nu"),
    ):
        _same(_number(ident, key), _number(norm, field, positive=True), key)
    _require(
        ident.get("S_source") == norm.get("area_basis")
        and ident.get("length_basis") == norm.get("length_basis"),
        "the reference geometry",
    )
    _same(
        _number(ident, "Re"),
        ident["U"] * norm["length"] / norm["nu"],
        "the Reynolds number",
    )
    avg, settlement = _section(solve, "averaging"), _section(solve, "settlement")
    first, last = _whole(avg, "first_iteration"), _whole(avg, "last_iteration")
    end = _whole(solve, "declared_iterations")
    complete = _section(solve, "completeness")
    _require(
        last == end == run.get("declared_iterations")
        and last - first + 1
        == _whole(avg, "iterations")
        == _whole(settlement, "window")
        and complete.get("complete") is True
        and complete.get("final_two_windows_contiguous") is True
        and solve.get("eligible") is True
        and settlement.get("settled_at_end") is True
        and _section(settlement, "components").get("settled_at_end") is True,
        "the final two iteration windows and component settlement",
    )
    v, e, t = (_section(q, k) for k in ("viscous", "empirical", "total"))
    # No time-domain C_V, C_P or residual is constructed here.
    projection = {
        **q,
        **{k: v.get(k) for k in (*VISCOUS, "one_plus_k", "C_F_ITTC57")},
        **{k: e.get(k) for k in EMPIRICAL},
        "bulb_rule": _section(q, "bulb"),
        "iteration_start": first,
        "iteration_end": last,
        "usable_for_estimate": solve.get("usable_for_estimate"),
    }
    return {
        **summary,
        "quick_estimate": projection,
        "post": {"C_T": t.get("C_T"), "R_T": t.get("R_T_N")},
    }


def check_summary(run, marker, summary):
    """Return the recorded method. A missing method in an old record means Time-domain."""
    if not isinstance(summary, dict):
        raise InputError("The saved analysis has no result summary.")
    method = run.get("method", methods.DEFAULT)
    if (
        method not in methods.METHODS
        or summary.get("method", methods.DEFAULT) != method
        or ("quick_estimate" in summary) != (method == methods.QUICK_ESTIMATE)
    ):
        raise InputError(
            "The saved analysis and case use different calculation methods."
        )
    if method != methods.QUICK_ESTIMATE:
        return method

    for key in ("run_id", "analysis_id", "execution_id"):
        _require(_identifier(summary.get(key)) == marker.get(key), key)
    _require(run.get("run_id") == summary["run_id"], "the case identity")
    _require(
        bool(run.get("input_sha256"))
        and marker.get("input_sha256") == run["input_sha256"],
        "the case inputs",
    )
    _require(
        summary.get("diagnostic") is False
        and summary.get("execution_outcome") == "completed"
        and summary.get("execution_origin") == "local",
        "the completed local solve",
    )
    q = summary.get("quick_estimate")
    n, post = summary.get("normalization"), summary.get("post")
    _require(all(isinstance(x, dict) for x in (q, n, post)), "the saved components")
    _require(q.get("usable_for_estimate") is True, "force settlement and completeness")
    _require(isinstance(post.get("notes", []), list), "the estimate notes")
    for key in ("Fn", "U"):
        _same(
            _number(summary, key, positive=True), _number(run, key, positive=True), key
        )
    for key in ("area", "length"):
        _same(_number(n, key, positive=True), _number(run, key, positive=True), key)
        basis = key + "_basis"
        _require(isinstance(n.get(basis), str) and n[basis] == run.get(basis), basis)
    rho = _number(n, "rho", positive=True)
    nu = _number(n, "nu", positive=True)
    re = summary["U"] * n["length"] / nu
    _require(math.isfinite(re) and re > 0 and math.log10(re) > 2, "the Reynolds number")
    _same(_number(q, "C_F_ITTC57", positive=True), _ittc57(re), "ITTC-57 friction")
    total, shear, pressure = (_number(q, k) for k in VISCOUS)
    _require(total > 0, "the direction of drag")
    _balance(total, pressure, shear)
    _same(_number(q, "one_plus_k"), total / q["C_F_ITTC57"], "the form factor")
    for key in EMPIRICAL:
        _require(_number(q, key) >= 0, key)
    _require(
        isinstance(q.get("bulb_rule"), dict)
        and type(q["bulb_rule"].get("h_B_capped")) is bool,
        "the bulb rule",
    )
    ct = _number(post, "C_T", positive=True)
    _same(ct, total + sum(q[k] for k in EMPIRICAL), "the total resistance coefficient")
    _same(
        _number(post, "R_T", positive=True),
        0.5 * rho * summary["U"] * summary["U"] * n["area"] * ct,
        "the full-hull force in newtons",
    )
    start, end = q.get("iteration_start"), q.get("iteration_end")
    _require(
        type(start) is int and type(end) is int and 0 < start < end,
        "the iteration interval",
    )
    return method


def check_trace(summary, trace):
    """A reduced plot shows the computed force only. Never average its samples."""
    q = summary["quick_estimate"]
    _require(isinstance(trace, dict), "the iteration history")
    xs = trace.get("iteration")
    _require(
        trace.get("x") == "iteration"
        and isinstance(xs, list)
        and len(xs) == trace.get("display_sample_count")
        and trace.get("raw_sample_count") == q["solve"].get("samples"),
        "the iteration samples",
    )
    _require(
        isinstance(xs, list)
        and len(xs) >= 2
        and all(_finite(x) and x > 0 and x == int(x) for x in xs)
        and all(a < b for a, b in zip(xs, xs[1:]))
        and xs[0] <= q["iteration_start"]
        and xs[-1] == q["iteration_end"],
        "the iteration history",
    )
    for key in VISCOUS:
        values = trace.get(key)
        _require(
            isinstance(values, list)
            and len(values) == len(xs)
            and all(_finite(v) for v in values),
            key,
        )
    for total, shear, pressure in zip(*(trace[k] for k in VISCOUS)):
        _balance(total, pressure, shear)
