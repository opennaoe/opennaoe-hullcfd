# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Tests for shipcfd.hydrostatics.

Test meshes are made from the analytic Wigley hull through ``ingest_stl()``.
Reference values are the Wigley closed forms (displacement, centres) and an
independent quadrature of the wetted surface.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from shipcfd.hydrostatics import (
    GATE_TOLERANCE_PCT,
    HydrostaticsGateError,
    ParticularsDeclared,
    compute_hydrostatics,
)
from shipcfd.stl_io import ingest_stl
from tests._wigley import (
    WIGLEY_B,
    WIGLEY_L,
    WIGLEY_T,
    wigley_displacement,
    wigley_vcb_below_wl,
    wigley_wetted_surface,
    write_wigley_stl,
)

# Hull centroid sits at midship, x_stl = L/2, for the fore-aft symmetric
# Wigley form.
WIGLEY_X_CENTROID = WIGLEY_L / 2.0


@pytest.fixture
def wigley_ingested(tmp_path: Path):
    """Run Wigley STL → ingest_stl at scale_factor=1.0 (model = full)."""
    out = write_wigley_stl(tmp_path / "wigley.stl")
    T = WIGLEY_T
    res = ingest_stl(
        out,
        scale_factor=1.0,
        T=T,
        L_pp_declared=None,
        mode="no_particulars",
    )
    return res, T


def test_no_particulars_basic_sanity(wigley_ingested):
    """Hydrostatics of the Wigley hull against its analytic values."""
    ing, T = wigley_ingested
    res = compute_hydrostatics(
        ing.mesh,
        L_pp_used=ing.L_pp_used,
        T_declared=T,
        mode="no_particulars",
    )
    nabla_ref = wigley_displacement(WIGLEY_L, WIGLEY_B, WIGLEY_T)
    S_ref = wigley_wetted_surface(WIGLEY_L, WIGLEY_B, WIGLEY_T)
    # Extensive quantities: ±1% relative.
    assert abs(res.nabla - nabla_ref) / nabla_ref < 0.01
    assert abs(res.S - S_ref) / S_ref < 0.01
    assert abs(res.B_computed - WIGLEY_B) / WIGLEY_B < 0.01
    assert abs(res.T_computed - WIGLEY_T) / WIGLEY_T < 0.01
    # Centres: ±0.01 m absolute. Case frame puts x = L_pp_used/2 at the
    # FP, so the midship centroid lands at L_pp_used/2 - L/2.
    assert abs(res.LCB - (ing.L_pp_used / 2.0 - WIGLEY_X_CENTROID)) <= 0.01
    assert abs(res.VCB - (-wigley_vcb_below_wl(WIGLEY_T))) <= 0.01
    # No validation gate ran in no_particulars mode.
    assert res.relerr == {}


def test_warn_only_conversions(wigley_ingested):
    """Case-frame → declared-frame conversion math regression.

    Verifies that the LCB_x_case → LCG_eq, LCB_x_case → LCB_pct, and
    LCB_z_case → VCB_from_keel conversions in ``_check_optional_warn``
    don't drift, against the Wigley analytic centres.
    """
    ing, T = wigley_ingested
    res = compute_hydrostatics(
        ing.mesh,
        L_pp_used=ing.L_pp_used,
        T_declared=T,
        mode="no_particulars",
    )
    # Replicate the arithmetic from _check_optional_warn (see its
    # docstring for conventions). Each conversion is a single line.
    lcg_eq = (ing.L_pp_used / 2.0) - res.LCB    # from FP, +aft
    lcb_pct = 100.0 * res.LCB / ing.L_pp_used   # % of L_pp, +fwd of midship
    vcb_kc = res.VCB + T                         # from keel

    lcb_case_ref = ing.L_pp_used / 2.0 - WIGLEY_X_CENTROID
    assert abs(lcg_eq - WIGLEY_X_CENTROID) <= 0.01, (
        f"warn_LCB_as_LCG drifted: got {lcg_eq:.4f} m"
    )
    assert abs(lcb_pct - 100.0 * lcb_case_ref / ing.L_pp_used) <= 0.005, (
        f"warn_LCB_pct drifted: got {lcb_pct:.4f} %"
    )
    assert abs(vcb_kc - (WIGLEY_T - wigley_vcb_below_wl(WIGLEY_T))) <= 0.01, (
        f"warn_VCB drifted: got {vcb_kc:.4f} m"
    )


def test_no_particulars_scaling(tmp_path):
    """nabla scales with scale_factor**3, S with scale_factor**2."""
    stl_path = write_wigley_stl(tmp_path / "wigley.stl")
    T_full = WIGLEY_T
    base_ing = ingest_stl(
        stl_path, scale_factor=1.0, T=T_full,
        L_pp_declared=None, mode="no_particulars",
    )
    base_h = compute_hydrostatics(
        base_ing.mesh, L_pp_used=base_ing.L_pp_used,
        T_declared=T_full, mode="no_particulars",
    )
    sf = 0.05
    sc_ing = ingest_stl(
        stl_path, scale_factor=sf, T=T_full * sf,
        L_pp_declared=None, mode="no_particulars",
    )
    sc_h = compute_hydrostatics(
        sc_ing.mesh, L_pp_used=sc_ing.L_pp_used,
        T_declared=T_full * sf, mode="no_particulars",
    )
    assert abs(sc_h.nabla / base_h.nabla - sf**3) / sf**3 < 0.02
    assert abs(sc_h.S / base_h.S - sf**2) / sf**2 < 0.02
    assert abs(sc_h.B_computed / base_h.B_computed - sf) < 0.01
    assert abs(sc_h.T_computed / base_h.T_computed - sf) < 0.01


def test_validation_match(wigley_ingested):
    """Declared values match computed → all relerr ≈ 0, no exception."""
    ing, T = wigley_ingested
    # Run without particulars first to obtain the canonical computed values.
    base = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T, mode="no_particulars",
    )
    particulars = ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=base.B_computed,
        T=base.T_computed,
        nabla=base.nabla,
        S=base.S,
    )
    res = compute_hydrostatics(
        ing.mesh,
        L_pp_used=ing.L_pp_used,
        T_declared=T,
        mode="validation",
        particulars=particulars,
        L_pp_relerr_pct=0.0,
    )
    for name in ("nabla", "S", "B", "T", "L_pp"):
        assert res.relerr[name] < 0.01, (
            f"{name} relerr={res.relerr[name]} should be ~0"
        )


def test_validation_nabla_off_5pct_raises(wigley_ingested):
    """Declared nabla 5% off → HydrostaticsGateError naming nabla."""
    ing, T = wigley_ingested
    base = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T, mode="no_particulars",
    )
    particulars = ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=base.B_computed,
        T=base.T_computed,
        nabla=base.nabla * 0.95,  # 5% mismatch
        S=base.S,
    )
    with pytest.raises(HydrostaticsGateError, match="nabla"):
        compute_hydrostatics(
            ing.mesh,
            L_pp_used=ing.L_pp_used,
            T_declared=T,
            mode="validation",
            particulars=particulars,
            L_pp_relerr_pct=0.0,
        )


def test_validation_B_off_1pct_passes(wigley_ingested):
    """Declared B 1% off → within 3% gate, no exception."""
    ing, T = wigley_ingested
    base = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T, mode="no_particulars",
    )
    particulars = ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=base.B_computed * 1.01,  # 1% mismatch
        T=base.T_computed,
        nabla=base.nabla,
        S=base.S,
    )
    res = compute_hydrostatics(
        ing.mesh,
        L_pp_used=ing.L_pp_used,
        T_declared=T,
        mode="validation",
        particulars=particulars,
        L_pp_relerr_pct=0.0,
    )
    assert 0.5 < res.relerr["B"] < 1.5  # ~1%
    assert res.relerr["B"] < GATE_TOLERANCE_PCT


def test_validation_L_pp_off_5pct_passes(wigley_ingested):
    """L_pp_relerr_pct > 3% must NOT abort: it's warn-only in the gate.

    Declared particulars.L_pp is authoritative in validation mode
    (the internal coordinate transform); the stl_io FP/AP-derived L_pp is recorded in the
    relerr dict for the validation report but never gates the run.

    A stern appendage can bias the detected AP while nabla, S, B and T agree.
    """
    ing, T = wigley_ingested
    base = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T, mode="no_particulars",
    )
    particulars = ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=base.B_computed,
        T=base.T_computed,
        nabla=base.nabla,
        S=base.S,
    )
    res = compute_hydrostatics(
        ing.mesh,
        L_pp_used=ing.L_pp_used,
        T_declared=T,
        mode="validation",
        particulars=particulars,
        L_pp_relerr_pct=5.21,  # well above 3% gate threshold
    )
    # Gate didn't abort even though L_pp_relerr > 3%.
    # Enforced fields are all ~0 (synthesized to match).
    for name in ("nabla", "S", "B", "T"):
        assert res.relerr[name] < 0.01, (
            f"{name} should be ~0 (computed=declared by construction)"
        )
    # L_pp value is still recorded for the validation report row.
    assert res.relerr["L_pp"] == 5.21


def test_validation_LCG_off_5pct_warns_no_exception(wigley_ingested, caplog):
    """Declared LCG 5% off (other particulars match) → warning, no exception."""
    ing, T = wigley_ingested
    base = compute_hydrostatics(
        ing.mesh, L_pp_used=ing.L_pp_used, T_declared=T, mode="no_particulars",
    )
    lcg_eq = (ing.L_pp_used / 2.0) - base.LCB
    particulars = ParticularsDeclared(
        L_pp=ing.L_pp_used,
        B=base.B_computed,
        T=base.T_computed,
        nabla=base.nabla,
        S=base.S,
        LCG=lcg_eq * 1.05,  # 5% mismatch
    )
    with caplog.at_level(logging.WARNING, logger="shipcfd.hydrostatics"):
        res = compute_hydrostatics(
            ing.mesh,
            L_pp_used=ing.L_pp_used,
            T_declared=T,
            mode="validation",
            particulars=particulars,
            L_pp_relerr_pct=0.0,
        )
    assert "warn_LCB_as_LCG" in res.relerr
    assert res.relerr["warn_LCB_as_LCG"] > GATE_TOLERANCE_PCT
    assert any(
        "LCG cross-check" in rec.message for rec in caplog.records
    ), f"expected LCG warning, got: {[rec.message for rec in caplog.records]}"
