# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Post-process a completed OpenFOAM case: forces + motion → coefficients.

One public function :func:`process_case` reads the case's
``postProcessing/forces/<startTime>/force.dat`` and
``postProcessing/sixDoFRigidBodyState/<startTime>/sixDoFRigidBodyState.dat``,
checks convergence on the second-half averaging window, and returns a
:class:`PostResult` with full-ship resistance components, ITTC-57
friction, residual resistance, sinkage, trim, and convergence
diagnostics. Stateless, no side effects.

Cases of earlier versions. This version writes fixed-hull cases that are
solved in physical time. The source packages of versions 1.0.x could also
write a case whose hull moves, or one solved with local time stepping (LTS),
which has no physical time. Their histories can still be read here.

Half-body convention. The forces are integrated over the hull patch of
the port-side half-body mesh. The reported full-ship resistance is
``R_T = 2 · |F_x_total_half|``.

Convergence criteria (per signal):
- ``std_full / |mean_full|`` < 5%  AND
- ``|mean(q4) − mean(q3)| / |mean_full|`` < 2%
where ``mean_full`` is the mean over the second half (transient
discarded), and q3/q4 are the third and fourth quarters of the full
time series. Both force (``total_x``) and motion (``com_z``) must
converge for the overall ``converged`` flag to be ``True``.

Explicit averaging window. ``process_case(..., t_start=...)`` (CLI
``--t-start``) replaces the second half with ``[t_start, t_end]``,
``t_end`` being the last sample. Every windowed quantity — component means,
std/mean, drift, batch-means CI, sinkage and trim — then uses that window,
and the drift compares its two halves (split at the window midpoint). For
the default window that is exactly the q3-vs-q4 comparison above.
Time-accurate only; an LTS case rejects ``t_start``.

Statistical convergence (batch-means CI). The std/drift gate above is
correct for a monotone-settling signal but wrongly fails a *bounded
oscillation*: a sloshing mode of the domain can persist at finite amplitude,
so the force never plateaus although its mean is well determined. The
accepted marine-hydrodynamics treatment is the random uncertainty of the
mean from a single finite record via the **method of batch means**:
:func:`batch_means_ci` splits the settled window into a few contiguous
equal-time-span batches, treats the batch means as approximately
independent, and forms a Student-t confidence interval. ``process_case``
reports this alongside the strict gate (``force_mean_bm``, ``force_ci95``,
``C_T_ci95``, ``converged_stat``) — it NEVER overrides the strict flag;
both are recorded. References:
- Brouwer, Tukker, Klinkenberg & van Rijsbergen, *Ocean Eng.* 182 (2019)
  563–576 — random uncertainty of the mean from a single finite record,
  explicitly applied to CFD/EFD force signals.
- Schmeiser, *Oper. Res.* 30(3) (1982) — batch-count guidance: fewer than
  ~10 batches degrades CI quality, more than ~30 adds little.
- Conway, *Management Science* 10(1) (1963) — origin of the method.

Restart handling. OpenFOAM's writeFile puts each run's output in
``postProcessing/<fo>/<startTime>/<name>.dat``; if that file already exists
the new run writes ``<name>_<startTime>.dat`` instead (only the base name is
checked), so within a directory the unsuffixed file is always the older one.
Every ``<name>.dat`` / ``<name>_<number>.dat`` in every start-time directory
is read, ordered by directory time and then unsuffixed-before-suffixed, and
merged with restart truncation: before a file is appended, every sample
already collected with ``t >`` its directory time is dropped, as is any
sample at exactly one of its times (the later file wins). A file that would
END the record earlier than data already merged is ambiguous from names
alone — an aborted stub or a deliberate restart from an earlier time — so
only then are modification times consulted (:func:`_merge_restarts`).

OpenFOAM 2412 forces output format (verified from forces.C:425-495):
header lines start with ``#``; data lines are
``<time> (tx ty tz) (px py pz) (vx vy vz) [(porx pory porz)]``
where ``total = pressure + viscous + porous`` (already summed by
OpenFOAM). The optional porous vector is present only if the case has
porous regions; our cases don't, but the parser ignores trailing tokens
so either layout works.

sixDoFRigidBodyState format (verified from sixDoFRigidBodyState.C:65-177):
header lines start with ``#``; data lines are
``<time> (cor_x cor_y cor_z) (com_x com_y com_z) (rot_x rot_y rot_z)
(v_x v_y v_z) (omega_x omega_y omega_z)``. The ``rotation`` vector is
Euler angles (XYZ), and ``rot_y`` is the pitch about the body y-axis
(degrees when the function-object was configured with
``angleFormat degrees`` — which our controlDict template does).
"""

from __future__ import annotations

from shipcfd import command_name

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy import stats

logger = logging.getLogger(__name__)


# ---------------------- Convergence constants ----------------------

AVG_WINDOW_START_FRAC = 0.5  # discard first 50% as transient
Q3_END_FRAC = 0.75  # q3 = [0.5, 0.75]·t_end, q4 = [0.75, 1.0]·t_end
CONV_STD_PCT_THRESHOLD = 5.0
CONV_DRIFT_PCT_THRESHOLD = 2.0
MIN_AVG_SAMPLES = 100

# ---------------------- Batch-means CI (bounded oscillation) -------
# Default batch count for batch_means_ci. With 6 batches a settled window of 30 s
# gives batches of 5 s, close to the period of a typical sloshing mode of the
# domain. Shorter batches correlate the batch means and underestimate the
# interval. Schmeiser (1982): fewer than ~10 batches is acceptable when the record
# is short; the batch span must reach the period.
BM_DEFAULT_N_BATCHES = 6
BM_DEFAULT_CONFIDENCE = 0.95
BM_MIN_SAMPLES_PER_BATCH = 10  # below this a batch mean is too noisy
# converged_stat: the batch-means 95% CI halfwidth is within 5% of |mean|.
CONV_STAT_CI_FRAC_THRESHOLD = 0.05

# LTS (local time stepping) has no physical time — the "time" column is a
# pseudo-iteration counter. There is no wave transient to discard, so we
# average the final CONVERGED window (last 20% of iterations) instead of the
# second half, with the same std/drift plateau check. The drift split sits at
# the window midpoint (0.9), i.e. compares [0.8,0.9] vs [0.9,1.0].
LTS_AVG_WINDOW_START_FRAC = 0.8
LTS_Q_MID_FRAC = 0.9


# ---------------------- ITTC-57 friction line ----------------------

ITTC57_NUMERATOR = 0.075
ITTC57_OFFSET = 2.0  # log10(Re) - 2


# ---------------------- Half-body factor ---------------------------

HALF_BODY_FACTOR = 2.0


# ---------------------- File layout --------------------------------

FORCES_SUBDIR = "postProcessing/forces"
MOTION_SUBDIR = "postProcessing/sixDoFRigidBodyState"
FORCE_FILENAME = "force.dat"
MOTION_FILENAME = "sixDoFRigidBodyState.dat"

# A file that would end the merged record early is judged against the newest
# file it would truncate: older by more than this -> stale stub (skipped);
# newer by more than this -> deliberate restart (applied); otherwise -> error.
RESTART_MTIME_TOL_S = 60.0


# ---------------------- Column indices -----------------------------

# After stripping parens, force.dat data lines have:
#   col 0: time
#   cols 1-3: total (x, y, z)        — total = pressure + viscous + porous
#   cols 4-6: pressure (x, y, z)
#   cols 7-9: viscous (x, y, z)
#   cols 10-12: porous (x, y, z)     — optional; ignored
FORCE_COL_TIME = 0
FORCE_COL_TOTAL_X = 1
FORCE_COL_PRESSURE_X = 4
FORCE_COL_VISCOUS_X = 7
FORCE_N_COLS = 10  # parser truncates to first 10 tokens

# After stripping parens, sixDoFRigidBodyState.dat data lines have:
#   col 0: time
#   cols 1-3: centreOfRotation (x, y, z)
#   cols 4-6: centreOfMass (x, y, z)        — com_z at col 6
#   cols 7-9: rotation (x, y, z)            — rot_y at col 8 (Euler XYZ, degrees)
#   cols 10-12: velocity (x, y, z)
#   cols 13-15: angular velocity (x, y, z)
MOTION_COL_TIME = 0
MOTION_COL_COM_Z = 6
MOTION_COL_ROT_Y = 8
MOTION_N_COLS = 16


# ---------------------- Errors -------------------------------------


class PostProcessingError(Exception):
    """Raised on missing/unreadable outputs or insufficient samples."""


# ---------------------- Output dataclass ---------------------------


@dataclass
class BatchMeansResult:
    """Result of :func:`batch_means_ci`.

    Attributes
    ----------
    mean
        Mean of the batch means (grand mean of the record).
    ci_halfwidth
        Half-width of the two-sided confidence interval on ``mean``
        (same units as the signal). The interval is ``mean ± ci_halfwidth``.
    n_batches
        Number of contiguous equal-time-span batches used.
    batch_means
        The per-batch time-integral means (sample means in LTS mode).
    edges
        The batch boundaries in time (length ``n_batches + 1``).
    """

    mean: float
    ci_halfwidth: float
    n_batches: int
    batch_means: np.ndarray
    edges: np.ndarray = field(default_factory=lambda: np.empty(0))


@dataclass
class PostResult:
    """Output of :func:`process_case`. All forces in newtons, all
    coefficients dimensionless, sinkage in metres, trim in degrees."""

    # Half-body integrated forces (window means, N)
    F_x_pressure_half: float
    F_x_viscous_half: float
    F_x_total_half: float

    # Full-ship dimensional resistance
    R_T: float  # = HALF_BODY_FACTOR · |F_x_total_half|

    # Coefficients
    C_T: float
    C_F: float  # ITTC-57
    C_R: float  # = C_T - (1 + form_factor) · C_F
    C_W: float  # always NaN (waves are not decomposed)

    # Reynolds (informational)
    Re: float

    # Motion finals (model scale)
    sinkage: float  # m, positive = hull settled down
    trim: float  # degrees, positive = bow up

    # Convergence diagnostics
    converged: bool  # converged_force AND converged_motion
    converged_force: bool
    converged_motion: bool
    averaging_window_start: float  # s, first time in window
    averaging_window_end: float  # s, last time in window
    n_samples_force: int
    n_samples_motion: int
    force_std_over_mean_pct: float
    force_drift_pct: float
    motion_std_over_mean_pct: float
    motion_drift_pct: float

    # Statistical convergence (batch-means CI on total force x, same window
    # as the strict gate). NEVER overrides `converged` — reported alongside.
    # Defaulted so hand-built PostResults (tests) need not supply them; a
    # real process_case always sets them.
    force_mean_bm: float = math.nan  # N, mean of batch means
    force_ci95: float = math.nan  # N, 95% CI halfwidth on the force mean
    C_T_ci95: float = math.nan  # C_T-space 95% CI halfwidth (force_ci95 scaled)
    converged_stat: bool = False  # force_ci95/|force_mean_bm| <= 5%

    # Components of C_T from the force history (window means), and what the
    # report draws: C_P from the pressure force, C_V from the wall shear
    # force (C_P + C_V = C_T); coef_per_newton turns a half-body x-force in N
    # into a full-ship coefficient, signed so resistance is positive;
    # C_T_batch_means and batch_edges are the batch means behind C_T_ci95.
    C_P: float = math.nan
    C_V: float = math.nan
    coef_per_newton: float = math.nan
    C_T_batch_means: np.ndarray = field(default_factory=lambda: np.empty(0))
    batch_edges: np.ndarray = field(default_factory=lambda: np.empty(0))

    notes: list[str] = field(default_factory=list)

    averaging_method: str = "unavailable"
    averaging_duration_s: float = math.nan
    time_step_min_s: float = math.nan
    time_step_median_s: float = math.nan
    time_step_max_s: float = math.nan

    @classmethod
    def skipped(cls, notes: list[str]) -> PostResult:
        """A vacuous result for a case whose solve was skipped (e.g. the
        mesh-coverage gate failed). All physical quantities are NaN and
        ``converged`` is False, so the output row is unmistakably a
        non-solve; ``notes`` carries the reason. Keeps the bad case visible
        in the dataset rather than dropping it silently.
        """
        nan = float("nan")
        return cls(
            F_x_pressure_half=nan,
            F_x_viscous_half=nan,
            F_x_total_half=nan,
            R_T=nan,
            C_T=nan,
            C_F=nan,
            C_R=nan,
            C_W=nan,
            Re=nan,
            sinkage=nan,
            trim=nan,
            converged=False,
            converged_force=False,
            converged_motion=False,
            averaging_window_start=nan,
            averaging_window_end=nan,
            n_samples_force=0,
            n_samples_motion=0,
            force_std_over_mean_pct=nan,
            force_drift_pct=nan,
            motion_std_over_mean_pct=nan,
            motion_drift_pct=nan,
            notes=list(notes),
        )


# ---------------------- Public API ---------------------------------


def process_case(
    case_dir: Path,
    L_pp_used: float,
    S: float,
    U_inlet: float,
    rho_water: float,
    nu_water: float,
    com_z_initial: float | None = None,
    form_factor: float = 0.0,
    solver_mode: str | None = None,
    t_start: float | None = None,
    diagnostic: bool = False,
) -> PostResult:
    """Process saved force histories from an OpenFOAM case directory.

    Parameters
    ----------
    case_dir
        The case directory; must contain
        ``postProcessing/forces/<startTime>/force.dat`` and
        ``postProcessing/sixDoFRigidBodyState/<startTime>/sixDoFRigidBodyState.dat``.
    L_pp_used
        Length between perpendiculars, model scale, metres.
    S
        Full-ship wetted surface, model scale, m². Comes from
        :attr:`shipcfd.hydrostatics.HydrostaticsResult.S` (full-ship, NOT
        half-body).
    U_inlet
        Inlet velocity magnitude, m/s. From
        :attr:`shipcfd.case_builder.CaseManifest.U_inlet`.
    rho_water, nu_water
        Water density (kg/m³) and kinematic viscosity (m²/s).
    com_z_initial
        Reference centre-of-mass z (case-frame, m) for sinkage. Callers
        SHOULD pass :attr:`CaseManifest`'s computed ``com_z`` for a
        stable reference. ``None`` falls back to the first motion sample
        — a safety net for cases without an explicit reference.
    form_factor
        Hull form factor ``k``. ``0.0`` means ``(1+k) = 1`` (no
        form-factor correction). For DTC, ``k = 0.094``: DTC model-scale
        form factor from double-body RANS; el Moctar, Shigunov and Zorn
        (2012), p. 53.
    solver_mode
        ``"time_accurate"`` or ``"lts"``. If ``None`` (default) it is
        inferred from ``system/fvSchemes`` (``localEuler`` → ``"lts"``),
        so a case is self-describing. Under ``"lts"`` there is no physical
        time, so the steady force is averaged over the final converged
        window (last 20% of iterations) instead of the second half.
    t_start
        Start of an explicit averaging window ``[t_start, t_end]`` in
        seconds, ``t_end`` being the last sample. ``None`` (default) keeps
        the second half. Applies to the force and motion signals alike;
        must lie within the force record and is rejected for LTS.
    diagnostic
        Explicitly permit provisional means from short histories with at
        least two distinct times. Fewer than 100 averaging samples always
        fail convergence and withhold the batch-means confidence interval.
        This does not establish that an interrupted run is reliable.

    Returns
    -------
    PostResult
        See class docstring.

    Raises
    ------
    PostProcessingError
        Missing files, empty time series, fewer than
        :data:`MIN_AVG_SAMPLES` samples in a normal averaging window, a
        ``t_start`` outside the force record, or ``t_start`` on an LTS case.
    """
    notes: list[str] = []

    if solver_mode is None:
        solver_mode = _infer_solver_mode(case_dir)
    if solver_mode == "lts" and t_start is not None:
        raise PostProcessingError(
            "t_start is not supported for solver_mode=lts: the time column "
            "is a pseudo-iteration counter and the final "
            f"{round((1 - LTS_AVG_WINDOW_START_FRAC) * 100)}% window is fixed"
        )
    if solver_mode == "lts":
        window_start = LTS_AVG_WINDOW_START_FRAC
        q_mid = LTS_Q_MID_FRAC
        notes.append(
            "solver_mode=lts: steady-state, averaging final "
            f"{round((1 - window_start) * 100)}% of pseudo-iterations"
        )
    else:
        window_start = AVG_WINDOW_START_FRAC
        q_mid = Q3_END_FRAC

    hist = load_histories(case_dir)
    notes.extend(hist.notes)
    forces_arr = hist.forces
    motion_arr = hist.motion
    motion_absent = motion_arr is None

    # Force convergence on total_x.
    time_f = forces_arr[:, FORCE_COL_TIME]
    total_x = forces_arr[:, FORCE_COL_TOTAL_X]
    pressure_x = forces_arr[:, FORCE_COL_PRESSURE_X]
    viscous_x = forces_arr[:, FORCE_COL_VISCOUS_X]

    conv_f, std_pct_f, drift_pct_f, mean_total_x, n_f, win_start, win_end = (
        _convergence_check(
            time_f,
            total_x,
            window_start,
            q_mid,
            t_start,
            time_weighted=solver_mode != "lts",
            allow_short=diagnostic,
        )
    )
    if n_f < MIN_AVG_SAMPLES:
        notes.append(f"DIAGNOSTIC ONLY: {n_f} samples in the averaging window, below {MIN_AVG_SAMPLES}. Provisional averages are shown; force convergence, statistical precision and resistance accuracy are not established.")

    # Window-mean pressure and viscous components (same window as total).
    win_mask_f = time_f >= _window_bounds(time_f, window_start, q_mid, t_start)[0]
    if solver_mode == "lts":
        F_x_pressure_half = float(pressure_x[win_mask_f].mean())
        F_x_viscous_half = float(viscous_x[win_mask_f].mean())
        averaging_method = "sample-count mean of pseudo-iterations (LTS)"
        batch_time, batch_force = time_f[win_mask_f], total_x[win_mask_f]
    else:
        F_x_pressure_half = _time_moments(time_f, pressure_x, win_start, win_end)[0]
        F_x_viscous_half = _time_moments(time_f, viscous_x, win_start, win_end)[0]
        averaging_method = "piecewise-linear physical-time integral/v1"
        batch_time, batch_force = _time_window(time_f, total_x, win_start, win_end)
    notes.append("Averaging estimator: " + averaging_method)
    F_x_total_half = float(mean_total_x)

    R_T = HALF_BODY_FACTOR * abs(F_x_total_half)

    # Coefficients.
    denom = 0.5 * rho_water * S * U_inlet**2
    if denom <= 0:
        raise PostProcessingError(
            f"coefficient denominator is non-positive "
            f"(0.5·ρ·S·U² = {denom}); check inputs"
        )
    C_T = R_T / denom
    # Full-ship coefficient per newton of half-body x-force, signed so that
    # resistance is positive; splits C_T into its pressure and shear parts.
    coef_per_newton = (-1.0 if F_x_total_half < 0 else 1.0) * HALF_BODY_FACTOR / denom
    C_P = coef_per_newton * F_x_pressure_half
    C_V = coef_per_newton * F_x_viscous_half
    Re = U_inlet * L_pp_used / nu_water
    C_F = _ittc57(Re)
    C_R = C_T - (1.0 + form_factor) * C_F
    C_W = float("nan")

    # Statistical convergence: batch-means 95% CI of the total-force mean over
    # the SAME window the strict gate uses. Reported alongside the strict flag,
    # never overriding it (right for a bounded oscillation the std/drift gate
    # wrongly fails). Too few windowed samples for the batch layout is
    # non-fatal here — record NaN/False and log, don't abort the case.
    try:
        if n_f < MIN_AVG_SAMPLES:
            raise PostProcessingError("Fewer than 100 averaging samples; diagnostic mean only, no confidence interval")
        bm = batch_means_ci(batch_time, batch_force, time_weighted=solver_mode != "lts")
        force_mean_bm = bm.mean
        force_ci95 = bm.ci_halfwidth
        converged_stat = (
            abs(force_mean_bm) > 0.0
            and force_ci95 / abs(force_mean_bm) <= CONV_STAT_CI_FRAC_THRESHOLD
        )
        # C_T scales linearly from |F_x_total_half| (R_T = 2·|F_x_half|;
        # C_T = R_T/denom), so the CI maps by the same HALF_BODY_FACTOR/denom.
        C_T_ci95 = HALF_BODY_FACTOR * force_ci95 / denom
        C_T_batch_means = coef_per_newton * bm.batch_means
        batch_edges = bm.edges
        notes.append(
            f"batch-means CI: mean={force_mean_bm:.4f} N, "
            f"ci95=±{force_ci95:.4f} N ({bm.n_batches} batches), "
            f"C_T_ci95=±{C_T_ci95:.3e}, converged_stat={converged_stat}"
        )
    except PostProcessingError as exc:
        force_mean_bm = float("nan")
        force_ci95 = float("nan")
        C_T_ci95 = float("nan")
        converged_stat = False
        C_T_batch_means = np.empty(0)
        batch_edges = np.empty(0)
        logger.info("batch-means CI not computed: %s", exc)
        notes.append(f"batch-means CI unavailable: {exc}")

    # Motion convergence on com_z. Vacuous values when motion file
    # is absent (motion_mode=fixed).
    if motion_absent:
        conv_m = True
        std_pct_m = 0.0
        drift_pct_m = 0.0
        n_m = 0
        sinkage = 0.0
        trim = 0.0
    else:
        time_m = motion_arr[:, MOTION_COL_TIME]
        com_z = motion_arr[:, MOTION_COL_COM_Z]
        rot_y = motion_arr[:, MOTION_COL_ROT_Y]

        conv_m, std_pct_m, drift_pct_m, mean_com_z, n_m, _, _ = _convergence_check(
            time_m,
            com_z,
            window_start,
            q_mid,
            t_start,
            time_weighted=solver_mode != "lts",
            allow_short=diagnostic,
        )

        if com_z_initial is None:
            com_z_initial = float(com_z[0])
            notes.append(
                f"com_z_initial not provided; using first motion sample = "
                f"{com_z_initial:.6f}"
            )
        sinkage = float(com_z_initial - mean_com_z)

        win_mask_m = time_m >= _window_bounds(time_m, window_start, q_mid, t_start)[0]
        trim = (
            float(rot_y[win_mask_m].mean())
            if solver_mode == "lts"
            else _time_moments(
                time_m,
                rot_y,
                max(
                    float(time_m[0]),
                    _window_bounds(time_m, window_start, q_mid, t_start)[0],
                ),
                float(time_m[-1]),
            )[0]
        )

    converged = conv_f and conv_m
    notes.append(
        f"force: converged={conv_f}, std%={std_pct_f:.3f}, "
        f"drift%={drift_pct_f:.3f}; motion: converged={conv_m}, "
        f"std%={std_pct_m:.3f}, drift%={drift_pct_m:.3f}"
    )
    unit = "pseudo-iterations" if solver_mode == "lts" else "s"
    notes.append(f"avg window {win_start:.2f}-{win_end:.2f} {unit}")

    return PostResult(
        F_x_pressure_half=F_x_pressure_half,
        F_x_viscous_half=F_x_viscous_half,
        F_x_total_half=F_x_total_half,
        R_T=R_T,
        C_T=C_T,
        C_F=C_F,
        C_R=C_R,
        C_W=C_W,
        Re=Re,
        sinkage=sinkage,
        trim=trim,
        converged=converged,
        converged_force=conv_f,
        converged_motion=conv_m,
        averaging_window_start=win_start,
        averaging_window_end=win_end,
        n_samples_force=n_f,
        n_samples_motion=n_m,
        force_std_over_mean_pct=std_pct_f,
        force_drift_pct=drift_pct_f,
        motion_std_over_mean_pct=std_pct_m,
        motion_drift_pct=drift_pct_m,
        force_mean_bm=force_mean_bm,
        force_ci95=force_ci95,
        C_T_ci95=C_T_ci95,
        converged_stat=converged_stat,
        C_P=C_P,
        C_V=C_V,
        coef_per_newton=coef_per_newton,
        C_T_batch_means=C_T_batch_means,
        batch_edges=batch_edges,
        notes=notes,
        averaging_method=averaging_method,
        averaging_duration_s=win_end - win_start if solver_mode != "lts" else math.nan,
        time_step_min_s=float(np.diff(batch_time).min())
        if solver_mode != "lts"
        else math.nan,
        time_step_median_s=float(np.median(np.diff(batch_time)))
        if solver_mode != "lts"
        else math.nan,
        time_step_max_s=float(np.diff(batch_time).max())
        if solver_mode != "lts"
        else math.nan,
    )


@dataclass
class Histories:
    """Merged force and motion histories of a case (see :func:`load_histories`)."""

    forces: np.ndarray  # (n, FORCE_N_COLS)
    motion: np.ndarray | None  # (m, MOTION_N_COLS); None if fixed
    notes: list[str] = field(default_factory=list)


def load_histories(case_dir: Path) -> Histories:
    """Read and merge every force and motion file of ``case_dir``, exactly
    as :func:`process_case` does (restart segments merged by
    :func:`_merge_restarts`). ``motion`` is ``None`` when there is no
    sixDoFRigidBodyState directory (motion_mode=fixed)."""
    notes: list[str] = []
    forces_files = _resolve_postproc_files(case_dir, FORCES_SUBDIR, FORCE_FILENAME)

    # A fixed hull has no motion file. The reader goes by the file, not by
    # a parameter.
    motion_dir = case_dir / MOTION_SUBDIR
    motion_absent = not motion_dir.is_dir()
    if motion_absent:
        logger.info(
            "sixDoFRigidBodyState.dat absent — assuming motion_mode=fixed, "
            "reporting sinkage=0, trim=0, motion convergence=True (vacuously)"
        )
        notes.append("motion file absent; assuming fixed motion mode")
        motion_files: list[Path] = []
    else:
        motion_files = _resolve_postproc_files(case_dir, MOTION_SUBDIR, MOTION_FILENAME)
    notes.append(
        f"forces files: {len(forces_files)}; motion files: {len(motion_files)}"
    )

    forces_arr, merge_note = _merge_restarts(forces_files, FORCE_N_COLS)
    if merge_note:
        notes.append(f"forces: {merge_note}")
    if motion_absent:
        motion_arr = None
        motion_n_samples_post = 0
    else:
        motion_arr, merge_note = _merge_restarts(motion_files, MOTION_N_COLS)
        if merge_note:
            notes.append(f"motion: {merge_note}")
        motion_n_samples_post = len(motion_arr)
    notes.append(
        f"forces: {len(forces_arr)} samples after concat/dedup; "
        f"motion: {motion_n_samples_post} samples"
    )

    return Histories(forces=forces_arr, motion=motion_arr, notes=notes)


# ---------------------- Public: batch-means CI ---------------------


def batch_means_ci(
    t: np.ndarray,
    y: np.ndarray,
    n_batches: int = BM_DEFAULT_N_BATCHES,
    confidence: float = BM_DEFAULT_CONFIDENCE,
    *,
    time_weighted: bool = True,
) -> BatchMeansResult:
    """Confidence interval on the mean of an oscillating record via batch means.

    Splits the (already-windowed) samples into ``n_batches`` contiguous
    **equal-time-span** batches — not equal-count, because OpenFOAM force
    sampling can be irregular in time — integrates its piecewise-linear
    interpolant over each complete batch, including interpolated boundaries,
    and forms a two-sided Student-t interval on the grand mean:

    ``mean = mean(batch_means)``;
    ``ci_halfwidth = t_{(1+confidence)/2, n-1} · std(batch_means, ddof=1) / √n``

    with the critical value from :func:`scipy.stats.t.ppf`.

    Independence assumption. The batch means are treated as independent, which
    holds only when each batch's **time span is at least the dominant
    oscillation period** of the signal. On a 30 s settled window the default
    ``n_batches=6`` gives 5 s batches. Do **not** raise ``n_batches`` to "tighten" the CI:
    once a batch is shorter than the period the batch means become correlated
    and the interval is **underestimated** (anti-conservative). More batches is
    not better; batch span ≥ period is the binding constraint (Schmeiser 1982).

    Parameters
    ----------
    t
        Sample times (s or pseudo-iterations), 1-D, ascending, already windowed
        to the settled region.
    y
        Signal samples aligned with ``t`` (e.g. total force x, N).
    n_batches
        Number of contiguous equal-time-span batches (default
        :data:`BM_DEFAULT_N_BATCHES`).
    confidence
        Two-sided confidence level (default :data:`BM_DEFAULT_CONFIDENCE`).
    time_weighted
        Physical-time integrals by default. False retains the historical
        sample-count treatment of LTS pseudo-iterations.

    Returns
    -------
    BatchMeansResult

    Raises
    ------
    PostProcessingError
        If ``t``/``y`` are empty, mismatched, or not 1-D; if ``n_batches < 2``;
        if the record spans zero time; or if any batch holds fewer than
        :data:`BM_MIN_SAMPLES_PER_BATCH` samples.
    """
    t = np.asarray(t, dtype=float)
    y = np.asarray(y, dtype=float)
    if t.ndim != 1 or y.ndim != 1 or t.shape != y.shape:
        raise PostProcessingError(
            f"batch_means_ci: t and y must be matching 1-D arrays "
            f"(got shapes {t.shape} and {y.shape})"
        )
    if t.size == 0:
        raise PostProcessingError("batch_means_ci: empty series")
    if (
        not np.all(np.isfinite(t))
        or not np.all(np.isfinite(y))
        or not np.all(np.diff(t) > 0)
    ):
        raise PostProcessingError(
            "batch_means_ci: finite strictly increasing times and finite values required"
        )
    if n_batches < 2:
        raise PostProcessingError(
            f"batch_means_ci: n_batches must be >= 2 (got {n_batches})"
        )
    t0 = float(t[0])
    t1 = float(t[-1])
    span = t1 - t0
    if span <= 0.0:
        raise PostProcessingError(
            f"batch_means_ci: record spans zero time (t0={t0}, t1={t1})"
        )

    edges = t0 + span * np.arange(n_batches + 1) / n_batches
    batch_means = np.empty(n_batches, dtype=float)
    for i in range(n_batches):
        lo = edges[i]
        hi = edges[i + 1]
        # Half-open [lo, hi) for all but the last batch, which is closed
        # [lo, hi] so the final sample (t == t1) lands in a batch.
        if i < n_batches - 1:
            mask = (t >= lo) & (t < hi)
        else:
            mask = (t >= lo) & (t <= hi)
        count = int(mask.sum())
        if count < BM_MIN_SAMPLES_PER_BATCH:
            raise PostProcessingError(
                f"batch_means_ci: batch {i} has {count} samples "
                f"(need >= {BM_MIN_SAMPLES_PER_BATCH}); the window is too short "
                f"or too sparsely sampled for {n_batches} batches"
            )
        batch_means[i] = (
            _time_moments(t, y, float(lo), float(hi))[0]
            if time_weighted
            else float(y[mask].mean())
        )

    mean = float(batch_means.mean())
    sd = float(batch_means.std(ddof=1))
    t_crit = float(stats.t.ppf((1.0 + confidence) / 2.0, n_batches - 1))
    ci_halfwidth = t_crit * sd / math.sqrt(n_batches)
    return BatchMeansResult(
        mean=mean,
        ci_halfwidth=ci_halfwidth,
        n_batches=n_batches,
        batch_means=batch_means,
        edges=edges,
    )


# ---------------------- Private helpers ----------------------------


def _infer_solver_mode(case_dir: Path) -> str:
    """Infer the solver mode from ``system/fvSchemes``: ``localEuler`` in the
    ddt scheme means LTS (steady state), otherwise time-accurate.

    Keeps a case self-describing (like inferring fixed motion from the
    absent sixDoF file). Defaults to ``"time_accurate"`` if fvSchemes is
    missing or unreadable — the historical behaviour.
    """
    fv = case_dir / "system" / "fvSchemes"
    try:
        text = fv.read_text()
    except OSError:
        return "time_accurate"
    return "lts" if "localEuler" in text else "time_accurate"


def _resolve_postproc_files(case_dir: Path, subdir: str, filename: str) -> list[Path]:
    """Return every ``case_dir/subdir/<startTime>/<name>[_<number>].dat``.

    ``<name>`` is ``filename`` without ``.dat``; ``<name>_<number>.dat`` is
    the file OpenFOAM writes when a restart finds ``<name>.dat`` already in
    the directory. Nothing else matches (e.g. ``moment.dat``). Ordered by
    ``startTime`` (the directory name as a float), then the unsuffixed file
    before suffixed ones (by suffix value) — i.e. oldest first within a
    directory. Non-numeric directories are silently skipped (e.g. OpenFOAM's
    ``.fxLock``). Raises :class:`PostProcessingError` if the parent
    directory is missing or no matching files are found.
    """
    base = case_dir / subdir
    if not base.is_dir():
        raise PostProcessingError(f"missing directory: {base}")
    stem = re.escape(filename.removesuffix(".dat"))
    pattern = re.compile(rf"^{stem}(?:_([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?))?\.dat$")
    keyed: list[tuple[float, bool, float, Path]] = []
    for d in base.iterdir():
        if not d.is_dir():
            continue
        try:
            start = float(d.name)
        except ValueError:
            continue
        for f in d.iterdir():
            m = pattern.match(f.name)
            if m is None or not f.is_file():
                continue
            suffix = m.group(1)
            keyed.append((start, suffix is not None, float(suffix or 0.0), f))
    if not keyed:
        raise PostProcessingError(f"no {filename} files under {base}/<startTime>/")
    keyed.sort(key=lambda k: k[:3])
    return [k[3] for k in keyed]


def _merge_restarts(paths: list[Path], n_cols: int) -> tuple[np.ndarray, str]:
    """Merge restart segments (ordered as by :func:`_resolve_postproc_files`).

    Before each file ``F`` (directory time ``t0``) is appended, every sample
    already merged with ``t > t0`` is dropped, and so is any sample at
    exactly one of ``F``'s times (the later file wins ties).

    If ``F``'s last sample is earlier than the merged record's last sample,
    ``F`` would end the record early — either an aborted stub left behind by
    a later full run, or a deliberate restart from an earlier time. Only
    then are modification times consulted: with ``M`` the newest mtime of
    the merged files holding samples at ``t > t0``, ``F`` is skipped as a
    stale restart stub if older than ``M − RESTART_MTIME_TOL_S``, applied if
    newer than ``M + RESTART_MTIME_TOL_S``, and otherwise (or with no usable
    mtimes) :class:`PostProcessingError` is raised naming the files.

    The result gets the historical final pass (stable sort on time, exact
    duplicates keep the last occurrence), so a single file merges exactly
    as before. Returns ``(array, note)``; ``note`` is ``""`` for a single
    file, else lists the files merged, restarts detected and files skipped.
    """

    def rel(p: Path) -> str:
        return f"{p.parent.name}/{p.name}"

    merged: np.ndarray | None = None
    owner = np.empty(0, dtype=int)  # index into `paths` of each merged row
    used: list[str] = []
    events: list[str] = []
    for i, path in enumerate(paths):
        arr = _parse_data_file(path, n_cols)
        if merged is None:
            merged, owner = arr, np.full(len(arr), i)
            used.append(rel(path))
            continue
        t0 = float(path.parent.name)
        if arr[-1, 0] < merged[-1, 0]:
            holders = sorted(set(owner[merged[:, 0] > t0].tolist()))
            held = [_mtime(paths[j]) for j in holders]
            m_new = None if None in held else max(held)
            m_f = _mtime(path)
            if m_new is not None and m_f is not None:
                if m_f < m_new - RESTART_MTIME_TOL_S:
                    events.append(
                        f"skipped stale restart stub {rel(path)} "
                        f"(t {arr[0, 0]:g}-{arr[-1, 0]:g}, older than the "
                        "run it would truncate)"
                    )
                    continue
                if m_f > m_new + RESTART_MTIME_TOL_S:
                    events.append(
                        f"{rel(path)} is newer than the data it truncates: "
                        f"applied as a restart from t={t0:g}"
                    )
                else:
                    m_f = None  # within tolerance -> ambiguous
            if m_new is None or m_f is None:
                desc = "; ".join(
                    f"{rel(paths[j])} t {merged[owner == j][0, 0]:g}-"
                    f"{merged[owner == j][-1, 0]:g} mtime {_mtime_str(paths[j])}"
                    for j in holders
                )
                raise PostProcessingError(
                    f"ambiguous restart layout: {rel(path)} "
                    f"(t {arr[0, 0]:g}-{arr[-1, 0]:g}, mtime "
                    f"{_mtime_str(path)}) would end the record before data "
                    f"already merged ({desc}), and modification times do not "
                    f"tell which run is newer (tolerance "
                    f"{RESTART_MTIME_TOL_S:g} s). Move the stale file aside "
                    f"and re-run."
                )
        keep = (merged[:, 0] <= t0) & ~np.isin(merged[:, 0], arr[:, 0])
        events.append(
            f"restart at t={t0:g} ({rel(path)}, dropped {int((~keep).sum())} samples)"
        )
        merged = np.concatenate([merged[keep], arr], axis=0)
        owner = np.concatenate([owner[keep], np.full(len(arr), i)])
        used.append(rel(path))
    assert merged is not None
    merged = _concatenate_and_dedup([merged])
    if len(paths) == 1:
        return merged, ""
    return merged, f"merged {', '.join(used)}; " + "; ".join(events)


def _mtime(path: Path) -> float | None:
    """File modification time (epoch s), or ``None`` if unavailable."""
    try:
        m = path.stat().st_mtime
    except OSError:
        return None
    return m if m > 0 else None


def _mtime_str(path: Path) -> str:
    """:func:`_mtime` as UTC text for error messages."""
    m = _mtime(path)
    if m is None:
        return "unknown"
    return datetime.fromtimestamp(m, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _parse_data_file(path: Path, expected_n_cols: int) -> np.ndarray:
    """Parse a force.dat or sixDoFRigidBodyState.dat file.

    Strips '#' headers and blank lines, replaces '(' and ')' with spaces,
    splits on whitespace, takes the first ``expected_n_cols`` tokens per
    data line. Returns shape ``(n_rows, expected_n_cols)``. Truncating
    trailing tokens lets the same parser handle optional porous columns
    (force.dat) or any future-version extensions.

    A solver that is still running may be half-way through writing the
    last line. If the file does not end with a newline, the last data line
    is dropped with a warning even if it parses; a last data line that does
    not parse is dropped likewise. A malformed line anywhere else raises
    :class:`PostProcessingError`.
    """
    text = path.read_text()
    lines = [
        s
        for s in (raw.strip() for raw in text.splitlines())
        if s and not s.startswith("#")
    ]
    raw_lines = text.splitlines()
    last_raw = raw_lines[-1].strip() if raw_lines else ""
    if not text.endswith("\n") and last_raw and not last_raw.startswith("#"):
        logger.warning(
            "%s: no newline after the last line %r; dropped as a partly "
            "written last line",
            path.name,
            last_raw,
        )
        lines.pop()
    rows: list[list[float]] = []
    for i, line in enumerate(lines):
        cleaned = line.replace("(", " ").replace(")", " ")
        tokens = cleaned.split()
        try:
            if len(tokens) < expected_n_cols:
                raise PostProcessingError(
                    f"{path.name}: expected at least {expected_n_cols} tokens, "
                    f"got {len(tokens)} in line: {line!r}"
                )
            try:
                rows.append([float(t) for t in tokens[:expected_n_cols]])
            except ValueError as e:
                raise PostProcessingError(
                    f"{path.name}: failed to parse floats in line: {line!r}"
                ) from e
        except PostProcessingError as e:
            if i < len(lines) - 1:
                raise
            logger.warning("%s; dropped as a partly written last line", e)
    if not rows:
        raise PostProcessingError(f"{path.name}: no data lines found")
    return np.array(rows, dtype=float)


def _concatenate_and_dedup(arrays: list[np.ndarray]) -> np.ndarray:
    """Concatenate arrays along axis 0; sort by time (col 0); drop
    duplicate timestamps keeping the LAST occurrence.

    The final normalisation pass of :func:`_merge_restarts` (which does the
    restart truncation). On its own it does NOT truncate on restart: it only
    collapses exactly equal timestamps, so overlapping runs would interleave.
    """
    if not arrays:
        raise PostProcessingError("no arrays to concatenate")
    arr = np.concatenate(arrays, axis=0)
    sort_idx = np.argsort(arr[:, 0], kind="stable")
    arr = arr[sort_idx]
    times = arr[:, 0]
    keep = np.ones(len(times), dtype=bool)
    # Within each run of equal timestamps, keep only the final row.
    keep[:-1] = times[1:] != times[:-1]
    return arr[keep]


def _window_bounds(
    time: np.ndarray,
    window_start: float = AVG_WINDOW_START_FRAC,
    q_mid: float = Q3_END_FRAC,
    t_start: float | None = None,
) -> tuple[float, float]:
    """Return ``(t_skip, t_split)``: window start and drift split time.

    Without ``t_start`` these are ``window_start · t_end`` and
    ``q_mid · t_end`` (fractions of the last sample time). With ``t_start``
    the window is ``[t_start, t_end]`` and the split is its midpoint.

    Raises :class:`PostProcessingError` if ``t_start >= t_end`` or
    ``t_start`` precedes the first sample.
    """
    t_end = float(time[-1])
    if t_start is None:
        return window_start * t_end, q_mid * t_end
    if t_start >= t_end:
        raise PostProcessingError(
            f"t_start={t_start} must be < t_end={t_end} (last sample)"
        )
    if t_start < float(time[0]):
        raise PostProcessingError(
            f"t_start={t_start} precedes the first sample at t={float(time[0])}"
        )
    return t_start, 0.5 * (t_start + t_end)


def _convergence_check(
    time: np.ndarray,
    signal: np.ndarray,
    window_start: float = AVG_WINDOW_START_FRAC,
    q_mid: float = Q3_END_FRAC,
    t_start: float | None = None,
    *,
    time_weighted: bool = True,
    allow_short: bool = False,
) -> tuple[bool, float, float, float, int, float, float]:
    """Convergence check on (time, signal) in the trailing averaging window.

    ``window_start`` is the fraction of ``t_end`` where the averaging window
    begins (0.5 = second half for time-accurate; 0.8 = last 20% for LTS).
    ``q_mid`` splits that window in two for the drift check (0.75 and 0.9
    respectively). The steady/plateau criteria are identical for both modes.
    An explicit ``t_start`` overrides both: the window is
    ``[t_start, t_end]`` and the drift split is its midpoint (see
    :func:`_window_bounds`).

    Returns ``(converged, std_pct, drift_pct, mean_full, n_samples,
    win_start, win_end)``. ``converged`` is True iff
    ``std_pct < CONV_STD_PCT_THRESHOLD`` AND
    ``drift_pct < CONV_DRIFT_PCT_THRESHOLD``.

    Raises :class:`PostProcessingError` if the averaging window has
    fewer than :data:`MIN_AVG_SAMPLES` samples.
    """
    if len(time) == 0:
        raise PostProcessingError("empty time series")
    t_end = float(time[-1])
    t_skip, t_q3_end = _window_bounds(time, window_start, q_mid, t_start)

    win_mask = time >= t_skip
    q3_mask = (time >= t_skip) & (time < t_q3_end)
    q4_mask = time >= t_q3_end

    n = int(win_mask.sum())
    if n < MIN_AVG_SAMPLES and not (allow_short and n >= 1 and len(time) >= 2):
        raise PostProcessingError(
            f"averaging window has {n} samples (need >= {MIN_AVG_SAMPLES}); "
            f"t_end={t_end}, t_skip={t_skip}"
        )

    window = signal[win_mask]
    start = max(float(time[0]), t_skip)
    if time_weighted:
        mean_full, std_full = _time_moments(time, signal, start, t_end)
    else:
        mean_full, std_full = float(window.mean()), float(window.std(ddof=0))
    abs_mean = abs(mean_full)
    eps = 1e-30
    std_pct = 100.0 * std_full / (abs_mean + eps)

    q3 = signal[q3_mask]
    q4 = signal[q4_mask]
    if time_weighted and start < t_q3_end < t_end:
        mean_q3 = _time_moments(time, signal, start, t_q3_end)[0]
        mean_q4 = _time_moments(time, signal, t_q3_end, t_end)[0]
        drift_pct = 100.0 * abs(mean_q4 - mean_q3) / (abs_mean + eps)
    elif q3.size == 0 or q4.size == 0:
        drift_pct = float("inf")
    else:
        mean_q3 = float(q3.mean())
        mean_q4 = float(q4.mean())
        drift_pct = 100.0 * abs(mean_q4 - mean_q3) / (abs_mean + eps)

    converged = (
        n >= MIN_AVG_SAMPLES and std_pct < CONV_STD_PCT_THRESHOLD and drift_pct < CONV_DRIFT_PCT_THRESHOLD
    )
    win_start = start if time_weighted else float(time[win_mask][0])
    win_end = float(time[win_mask][-1])
    return converged, std_pct, drift_pct, mean_full, n, win_start, win_end


def _time_window(time, signal, start, end):
    """Clip a piecewise-linear history with interpolated window boundaries."""
    time, signal = np.asarray(time, dtype=float), np.asarray(signal, dtype=float)
    if (
        time.ndim != 1
        or signal.shape != time.shape
        or len(time) < 2
        or not np.all(np.isfinite(time))
        or not np.all(np.isfinite(signal))
        or not np.all(np.diff(time) > 0)
    ):
        raise PostProcessingError(
            "physical-time averaging needs finite, strictly increasing, matching histories"
        )
    if not (
        math.isfinite(start)
        and math.isfinite(end)
        and time[0] <= start < end <= time[-1]
    ):
        raise PostProcessingError(
            "averaging interval must lie within the sampled physical-time record"
        )
    inside = (time > start) & (time < end)
    return np.r_[start, time[inside], end], np.r_[
        np.interp(start, time, signal), signal[inside], np.interp(end, time, signal)
    ]


def _time_moments(time, signal, start, end):
    """Exact first/central-second integrals of the linear interpolant."""
    t, y = _time_window(time, signal, start, end)
    if np.all(y == y[0]):
        return float(y[0]), 0.0
    dt = np.diff(t)
    duration = end - start
    mean = float(np.sum(dt * (y[:-1] + y[1:]) / 2) / duration)
    centered = y - mean
    variance = float(
        np.sum(
            dt
            * (centered[:-1] ** 2 + centered[:-1] * centered[1:] + centered[1:] ** 2)
            / 3
        )
        / duration
    )
    return mean, math.sqrt(max(0.0, variance))


def _ittc57(Re: float) -> float:
    """ITTC-57 friction line: ``0.075 / (log10(Re) - 2)^2``."""
    if Re <= 0:
        raise PostProcessingError(f"Re must be positive, got {Re}")
    return ITTC57_NUMERATOR / (math.log10(Re) - ITTC57_OFFSET) ** 2


# ---------------------- Post-process from a config ----------------------


class CaseBuildError(Exception):
    """``build_case`` failed while re-deriving a solved case's manifest."""


@dataclass
class PostRun:
    """A solved case post-processed from its config (:func:`post_from_config`)."""

    case_id: str
    fn: float
    config: object  # shipcfd.config.BatchConfig
    spec: object  # shipcfd.case_builder.CaseSpec
    experimental: object  # ExperimentalPoint or None
    form_factor: float
    manifest: object  # shipcfd.case_builder.CaseManifest
    S_used: float
    S_source: str
    post: PostResult
    record_path: Path | None = None  # Frozen preparation; execution unverified.


def solved_with_note(solved_with: dict) -> str:
    """The settings of a solved case that no case is prepared with, as one sentence."""
    settings = ", ".join(f"{key} {value}" for key, value in solved_with.items())
    return f"Configuration of the solved case: {settings}."


def post_from_config(
    config_path: Path, case_dir: Path, t_start: float | None = None
) -> PostRun:
    """Post-process an already-solved case from the config it was built from.

    The steps of ``run_case``, in the same order: the case is resolved from
    the config, ``build_case`` is re-run into a throwaway directory purely to
    obtain the deterministic :class:`~shipcfd.case_builder.CaseManifest`
    (the solved case directory is never modified), then
    :func:`process_case` reads the solved case. ``case_id`` and Fn are
    parsed from the case directory name ``<case_id>_Fn<nnn>``. Shared by
    :func:`main` and ``python -m shipcfd.report``, so both show the same
    numbers for the same ``t_start``. A configuration with a hull motion or a
    time integration that no case is prepared with is read for its histories
    and named in the notes.

    Raises :class:`~shipcfd.config.ConfigError` (directory name or config),
    :class:`CaseBuildError` and :class:`PostProcessingError`.
    """
    import dataclasses
    import tempfile

    from shipcfd.case_builder import (
        HydrostaticsGateError,
        build_case,
        reference_wetted_surface,
    )
    from shipcfd.config import ConfigError, load_batch_config
    from shipcfd.run_case import _resolve_case, _s_note
    from shipcfd.stl_io import STLDetectionError

    m = re.fullmatch(r"(.+)_Fn(\d{3})", case_dir.name)
    if m is None:
        raise ConfigError(
            f"case directory name {case_dir.name!r} is not <case_id>_Fn<nnn>"
        )
    case_id, fn = m.group(1), int(m.group(2)) / 1000.0

    config = load_batch_config(Path(config_path), solved=True)
    solved_with = config.solver.solved_with
    spec, experimental, case_form_factor = _resolve_case(config, case_id, fn)

    with tempfile.TemporaryDirectory() as tmp:
        try:
            manifest = build_case(
                dataclasses.replace(spec, case_dir=Path(tmp) / case_dir.name)
            )
        except (STLDetectionError, HydrostaticsGateError, ValueError) as e:
            raise CaseBuildError(str(e)) from e

    # The histories are averaged, and the report labelled, as the case was solved.
    manifest = dataclasses.replace(
        manifest, solver_mode=solved_with.get("solver_mode", manifest.solver_mode)
    )

    # Same normalization as run_case.
    S_used, S_source = reference_wetted_surface(spec, manifest)
    post = process_case(
        case_dir=case_dir,
        L_pp_used=manifest.L_pp_used,
        S=S_used,
        U_inlet=manifest.U_inlet,
        rho_water=manifest.rho_water,
        nu_water=manifest.nu_water,
        com_z_initial=manifest.com_z,
        form_factor=case_form_factor,
        solver_mode=manifest.solver_mode,
        t_start=t_start,
    )
    post.notes.append(_s_note(S_used, S_source, manifest.S))
    if solved_with:
        post.notes.append(solved_with_note(solved_with))
    return PostRun(
        case_id=case_id,
        fn=fn,
        config=config,
        spec=spec,
        experimental=experimental,
        form_factor=case_form_factor,
        manifest=manifest,
        S_used=S_used,
        S_source=S_source,
        post=post,
    )


def post_from_record(
    record_path: Path,
    t_start: float | None = None,
    *,
    output_case_dir: Path | None = None,
    diagnostic: bool = False,
) -> PostRun:
    """Analyse using frozen context, without rebuilding or naming-based Fn."""
    from shipcfd.run_case import _s_note
    from shipcfd.run_record import RunRecordError, load_run_record

    if t_start is not None and not math.isfinite(t_start):
        raise RunRecordError("averaging start must be finite")
    record = load_run_record(record_path)
    output = (
        record.case_dir if output_case_dir is None else Path(output_case_dir).resolve()
    )
    if not output.is_relative_to(record.path.parent):
        raise RunRecordError("execution outputs must belong to the recorded run")
    spec, manifest = record.spec, record.manifest
    post = process_case(
        case_dir=output,
        L_pp_used=manifest.L_pp_used,
        S=record.S_used,
        U_inlet=manifest.U_inlet,
        rho_water=manifest.rho_water,
        nu_water=manifest.nu_water,
        com_z_initial=manifest.com_z,
        form_factor=spec.form_factor,
        solver_mode=manifest.solver_mode,
        t_start=t_start,
        diagnostic=diagnostic,
    )
    post.notes.append(_s_note(record.S_used, record.S_source, manifest.S))
    post.notes.append(
        "Frozen preparation inputs; execution status unverified (diagnostic analysis)."
    )
    return PostRun(
        case_id=spec.case_id,
        fn=spec.Fn,
        config=None,
        spec=spec,
        experimental=record.experimental,
        form_factor=spec.form_factor,
        manifest=manifest,
        S_used=record.S_used,
        S_source=record.S_source,
        post=post,
        record_path=record.path,
    )


# ---------------------- CLI (post-process only) ----------------------


def main(argv: list[str] | None = None) -> int:
    """Post-process an already-solved case and append its report row.

    Thin wrapper for runs meshed and solved outside ``run_case`` (e.g. with
    the cluster scripts): :func:`post_from_config` post-processes the case
    and :func:`~shipcfd.validation.write_validation_row` appends the row.
    ``run_seconds`` is unknown here and is written as NaN.

    CLI::

        python -m shipcfd.post --config <config.yaml> \\
            --case-dir cases/batch/<case_id>_Fn<nnn> [--t-start SECONDS]

    ``--t-start`` sets an explicit averaging window ``[t_start, t_end]``
    (see :func:`process_case`); without it the second half is used.
    """
    import argparse

    from shipcfd.config import ConfigError
    from shipcfd.run_case import (
        EXIT_BUILD_ERROR,
        EXIT_CONFIG_ERROR,
        EXIT_OK,
        EXIT_POST_ERROR,
        _setup_logging,
        report_csv_path,
    )
    from shipcfd.validation import write_validation_row

    p = argparse.ArgumentParser(
        prog=command_name("post"),
        description=(
            "Post-process an already-solved case directory and append its "
            "row to the report CSV."
        ),
    )
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", help="The config the case was built from")
    source.add_argument(
        "--record", type=Path, help="Frozen input.json; write a new diagnostic analysis"
    )
    p.add_argument(
        "--case-dir",
        help="Solved case directory, named <case_id>_Fn<nnn>",
    )
    p.add_argument(
        "--t-start",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "Start of the averaging window [t_start, t_end] in seconds "
            "(default: second half of the run). Time-accurate cases only."
        ),
    )
    p.add_argument("--verbose", action="store_true", help="INFO-level logging")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    if args.record:
        if args.case_dir:
            p.error("--record uses its recorded case directory; omit --case-dir")
        from shipcfd.run_record import write_record_analysis

        try:
            out = write_record_analysis(args.record, args.t_start)
        except (ConfigError, PostProcessingError, OSError) as exc:
            logger.error("recorded analysis failed: %s", exc)
            return EXIT_POST_ERROR
        print(out)
        return EXIT_OK
    if not args.case_dir:
        p.error("--case-dir is required with --config")

    try:
        run = post_from_config(Path(args.config), Path(args.case_dir), args.t_start)
    except ConfigError as e:
        logger.error("config error: %s", e)
        return EXIT_CONFIG_ERROR
    except CaseBuildError as e:
        logger.error("build_case failed: %s", e)
        return EXIT_BUILD_ERROR
    except PostProcessingError as e:
        logger.error("process_case failed: %s", e)
        return EXIT_POST_ERROR

    post, experimental = run.post, run.experimental
    report_csv = report_csv_path(run.config, run.case_id)
    write_validation_row(
        manifest=run.manifest,
        post=post,
        experimental_C_T=(
            experimental.C_T_e3 / 1000.0 if experimental is not None else None
        ),
        experimental_R_T_N=(experimental.R_T_N if experimental is not None else None),
        tolerance_pct=run.spec.tolerance_pct,
        output_csv=report_csv,
        run_seconds=float("nan"),
        form_factor=run.form_factor,
        S_used=run.S_used,
        S_source=run.S_source,
    )
    print(f"case_id={run.case_id} Fn={run.fn} C_T={post.C_T:.3e} -> {report_csv}")
    return EXIT_OK


if __name__ == "__main__":
    import sys

    sys.exit(main())
