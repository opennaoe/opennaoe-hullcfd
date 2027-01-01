# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Schema parser for ``batch_config.yaml``.

Public function :func:`load_batch_config` reads + validates the YAML
and returns a typed :class:`BatchConfig`. Violations raise :class:`ConfigError` with the offending field path.

Path resolution conventions.
    Input paths (``stl_path`` per validation case) are resolved against
    the **config file's directory**. Output paths (``output_dir``) are resolved
    against **cwd at invocation time**.
    Users typically run from the project root where ``outputs/`` is
    the canonical location; for stability across cwd changes, put
    absolute paths in the YAML.

Environment cascade (validation mode).
    Per-case environment overrides cascade ``case.environment`` →
    top-level ``environment`` → built-in defaults. config.py resolves
    at load time so every :class:`ValidationCase` ends up with a
    fully-populated :class:`EnvironmentConfig`.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from shipcfd.hydrostatics import ParticularsDeclared, ParticularsPartial

logger = logging.getLogger(__name__)


# ---------------------- Constants ----------------------------------

SCHEMA_VERSION = 2
DEFAULT_OUTPUT_DIR = "outputs"
DEFAULT_TOLERANCE_PCT = 10.0

# Plausible ranges for fresh / towing-tank water over ~5-30 °C. These are
# warn-only sanity bounds (logging.warning, never raise) to catch a
# wrong-tank pick or a units slip — not a hard gate. Fresh water density
# spans ~995-1000 kg/m³ over that range (bracketed a little wider); the
# kinematic viscosity spans ~0.80e-6 (30 °C) to ~1.52e-6 (5 °C), bracketed
# to [0.9e-6, 1.5e-6] for the towing-tank-typical 10-25 °C band.
RHO_WATER_PLAUSIBLE = (990.0, 1006.0)  # kg/m³
NU_WATER_PLAUSIBLE = (0.9e-6, 1.5e-6)  # m²/s

# Known towing-tank water fingerprints (rho_water, nu_water) → label.
# Purely informational: an INFO echo names the tank when the resolved
# props match an entry within WATER_FINGERPRINT_TOL (fractional, each).
# Not a gate — an unmatched combination just echoes the values unnamed.
WATER_FINGERPRINT_TOL = 0.005  # 0.5 % on each of rho, nu
KNOWN_WATER_FINGERPRINTS = {
    (998.8, 1.09e-6): "DTC SVA Potsdam ~15°C",
    (999.1, 1.13902e-6): "KCS ITTC 15°C fresh water (Tokyo-2015/Kim 2001)",
}

# The hull is fixed and the solve advances in physical time. A configuration and a saved
# record name both, and no other value is accepted.
MOTION_MODE = "fixed"
SOLVER_MODE = "time_accurate"

# The time integration of a case that is already solved, as :mod:`shipcfd.post` averages its
# histories: in physical time, or with local time stepping.
SOLVED_SOLVER_MODES = (SOLVER_MODE, "lts")

# STL x-orientation declarations (validation mode). Must mirror
# shipcfd.stl_io.SUPPORTED_ORIENTATIONS; duplicated as literals to
# keep config decoupled from stl_io.
VALID_STL_ORIENTATIONS = ("bow_at_x0_aft", "bow_at_xLpp_fwd")
DEFAULT_STL_ORIENTATION = "bow_at_x0_aft"

# Highest Froude number at which Time-domain simulation was compared with
# measurements (KCS Fn 0.108-0.282, DTC Fn 0.174-0.218; see Verification and
# validation in the application). A higher Fn is accepted with a warning.
VALIDATED_FN_MAX = 0.282


def speed_range_note(fn: float) -> str | None:
    """The note recorded with a case whose Fn is above :data:`VALIDATED_FN_MAX`.

    build_case adds it to the case manifest, so it is kept in the run record and
    the notes column of the report and dataset CSV rows, and the interface shows
    it with the preparation notes. None within range.
    """
    if fn <= VALIDATED_FN_MAX:
        return None
    return (
        f"WARNING: Fn {fn:g} is above {VALIDATED_FN_MAX:g}, the highest Froude "
        "number at which this tool's archived runs were compared with "
        "measurements. The fixed-attitude result is an extrapolation "
        "(validation range: above)."
    )


# ---------------------- Errors -------------------------------------


class ConfigError(Exception):
    """Raised on schema violation, missing file, or invalid value.

    Message includes the offending field path (e.g.
    ``validation.cases[2].fn_sweep[0]: value 0.108 outside canonical set``).
    """


# ---------------------- Dataclasses --------------------------------


@dataclass
class MeshConfig:
    """Mesh preset name plus optional numeric override knobs.

    ``snappy_surface_level`` overrides the preset's hull surface
    max-level; ``fs_band_cells_per_wavelength`` overrides the preset's
    free-surface inner-box refinement level (drives FS resolution
    directly); ``boundary_layers`` overrides the prism-layer count.
    """

    preset: Literal[
        "coarse", "medium", "medium-fine", "fine", "fine-fs-coarse", "extra-fine",
        "wf-A", "wf-B", "wf-C",
    ]
    snappy_surface_level: int | None = None
    fs_band_cells_per_wavelength: int | None = None
    boundary_layers: int | None = None
    # GCI grid-study knobs (see domain.GRID_STUDY_*). ``h0_ratio_override``
    # replaces the preset's h0_ratio verbatim; ``freeze_levels`` pins every
    # refinement level + box geometry to the values of the preset so only
    # the background cell size varies. Validation (in _parse_mesh_config):
    # freeze_levels REQUIRES h0_ratio_override, and an override WITHOUT freeze
    # is rejected — scaling h0 alone would silently jump refinement levels and
    # break the uniform grid ratio the GCI math requires.
    h0_ratio_override: float | None = None
    freeze_levels: bool = False


@dataclass
class SolverConfig:
    end_time: float
    write_interval: float
    n_cores: int
    # The time the run starts from: 0 for a new solve, the saved time for a continuation.
    # OpenFOAM counts the field saves from it, so it is end_time - start_time that must be a
    # whole number of write intervals; it is only checked, not written to the case.
    start_time: float = 0.0
    motion_mode: Literal["fixed"] = MOTION_MODE
    solver_mode: Literal["time_accurate"] = SOLVER_MODE
    # Wave-damping sponge zone (coded fvOption momentum sink; see
    # shipcfd/wave_damping.py). Default ON.
    wave_damping: bool = True
    # Always off. The key stands in saved configurations and records.
    stabilized_turbulence: Literal[False] = False
    # Filled when the configuration of a solved case is read for its analysis
    # (``load_batch_config(solved=True)``): the three settings above where it has other values.
    # No case is prepared or solved with them.
    solved_with: dict[str, Any] = field(default_factory=dict)


@dataclass
class EnvironmentConfig:
    # rho_water / nu_water have NO physical default: a silently-applied
    # default corrupts Re, C_F and C_T. They are required per operative case
    # and validated by _require_water_props (None → ConfigError). Air and
    # gravity keep universal defaults.
    rho_water: float | None = None
    nu_water: float | None = None
    rho_air: float = 1.0
    nu_air: float = 1.48e-5
    g: float = 9.81


@dataclass
class ExperimentalPoint:
    """One measured EFD data point at a single Fn.

    ``C_T_e3`` is the YAML-stored value (× 10³, e.g. 3.5 for a coefficient of
    3.5 × 10⁻³). Convert to raw C_T via ``C_T_e3 / 1000.0`` at the call
    site. ``R_T_N`` (full-ship, newtons) is optional; missing → None.
    """

    Fn: float
    C_T_e3: float
    R_T_N: float | None = None


@dataclass
class ValidationCase:
    """One validation case (one hull) with all per-case settings resolved."""

    case_id: str
    stl_path: Path
    scale_factor: float
    particulars: ParticularsDeclared
    fn_sweep: list[float]
    experimental: list[ExperimentalPoint]
    environment: EnvironmentConfig  # always resolved at load time
    tolerance_pct: float = DEFAULT_TOLERANCE_PCT
    form_factor: float = 0.0
    stl_orientation: str = DEFAULT_STL_ORIENTATION


@dataclass
class ValidationConfig:
    cases: list[ValidationCase]
    default_tolerance_pct: float = DEFAULT_TOLERANCE_PCT
    output_dir: Path = field(default_factory=lambda: Path(DEFAULT_OUTPUT_DIR))


@dataclass
class PredictionCase:
    """One prediction case (a hull with no required experimental data).

    ``particulars`` may be partial (at least ``T`` or ``nabla``);
    ``experimental`` may be empty or cover any subset of ``fn_sweep``.
    """

    case_id: str
    stl_path: Path
    scale_factor: float
    particulars: ParticularsPartial
    fn_sweep: list[float]
    experimental: list[ExperimentalPoint]
    environment: EnvironmentConfig  # always resolved at load time
    tolerance_pct: float = DEFAULT_TOLERANCE_PCT
    form_factor: float = 0.0
    stl_orientation: str = DEFAULT_STL_ORIENTATION
    orientation_check: bool = True
    # True: the hull is used with its lowest point moved to z = 0.
    keel_to_z0: bool = False


@dataclass
class PredictionConfig:
    cases: list[PredictionCase]
    default_tolerance_pct: float = DEFAULT_TOLERANCE_PCT
    output_dir: Path = field(default_factory=lambda: Path(DEFAULT_OUTPUT_DIR))


@dataclass
class BatchConfig:
    schema_version: int
    mode: Literal["validation", "prediction"]
    mesh: MeshConfig
    solver: SolverConfig
    environment: EnvironmentConfig
    validation: ValidationConfig | None = None
    prediction: PredictionConfig | None = None


# ---------------------- Public API ---------------------------------


def load_batch_config(path: str | Path, *, solved: bool = False) -> BatchConfig:
    """Load, validate, and return a :class:`BatchConfig` from YAML.

    ``solved`` is for the analysis of a case that is already solved, which reads the
    configuration and writes no case. Other values of ``solver.motion_mode``,
    ``solver.solver_mode`` and ``solver.stabilized_turbulence`` are then kept in
    :attr:`SolverConfig.solved_with` and not refused.

    Raises
    ------
    ConfigError
        Schema violation, missing required field, or invalid value.
    """
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    config_dir = path.parent

    data = _load_yaml(path)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level must be a YAML mapping")

    _validate_schema_version(data)
    mode = data.get("mode")
    if mode not in ("validation", "prediction"):
        raise ConfigError(
            f"mode: must be 'validation' or 'prediction', got {mode!r}"
        )

    if "mesh" not in data:
        raise ConfigError("mesh: required")
    mesh = _parse_mesh_config(data["mesh"])

    if "solver" not in data:
        raise ConfigError("solver: required")
    solver = _parse_solver_config(data["solver"], solved=solved)

    top_env = _parse_environment(data.get("environment"), base=None)

    if mode == "prediction":
        prediction = _parse_prediction(data, config_dir, top_env)
        return BatchConfig(
            schema_version=SCHEMA_VERSION,
            mode=mode,
            mesh=mesh,
            solver=solver,
            environment=top_env,
            prediction=prediction,
        )

    # Each case carries (and is validated for) its own resolved
    # environment; the top-level env may be partial.
    validation = _parse_validation(data, config_dir, top_env)

    return BatchConfig(
        schema_version=SCHEMA_VERSION,
        mode=mode,
        mesh=mesh,
        solver=solver,
        environment=top_env,
        validation=validation,
    )


# ---------------------- Private helpers ----------------------------


def _load_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"{path}: failed to parse YAML: {e}") from e


def _resolve_path(p: str | Path, config_dir: Path) -> Path:
    """Resolve a config-relative path against ``config_dir``."""
    pp = Path(p)
    if pp.is_absolute():
        return pp
    return (config_dir / pp).resolve()


def _validate_schema_version(data: dict) -> None:
    v = data.get("schema_version")
    if v != SCHEMA_VERSION:
        raise ConfigError(f"schema_version: must be {SCHEMA_VERSION}, got {v!r}")


def _parse_mesh_config(data: Any) -> MeshConfig:
    if not isinstance(data, dict):
        raise ConfigError("mesh: must be a mapping")
    preset = data.get("preset")
    # wf-A/B/C have layers of absolute thickness.
    valid_presets = (
        "coarse", "medium", "medium-fine", "fine", "fine-fs-coarse", "extra-fine",
        "wf-A", "wf-B", "wf-C",
    )
    if preset not in valid_presets:
        raise ConfigError(
            f"mesh.preset: must be one of {valid_presets}, got {preset!r}"
        )
    if "target_yplus" in data:
        logger.warning(
            "mesh.target_yplus is retired (meshing modernization) and "
            "ignored; y+ is governed by boundary_layers and hull surface "
            "level. Remove it from the config to silence this warning."
        )
    h0_ratio_override = _optional_float(
        data.get("h0_ratio_override"), "mesh.h0_ratio_override"
    )
    freeze_levels = bool(data.get("freeze_levels", False))
    # Never allow a silent level jump: fs_auto_level / yplus_target_level derive
    # refinement LEVELS from h0, so scaling h0 without freezing the levels would
    # push a grid onto a different refinement level and destroy the uniform GCI
    # ratio. Freezing without an override is a no-op that hides intent.
    if freeze_levels and h0_ratio_override is None:
        raise ConfigError(
            "mesh.freeze_levels=true requires mesh.h0_ratio_override "
            "(it freezes refinement levels/geometry so ONLY h0 varies — there "
            "is nothing to freeze against without an h0 override)."
        )
    if h0_ratio_override is not None and not freeze_levels:
        raise ConfigError(
            "mesh.h0_ratio_override requires mesh.freeze_levels=true: fs_auto_level "
            "and yplus_target_level derive refinement LEVELS from h0, so scaling "
            "h0 alone would jump a level (e.g. fs_inner 2->3) and break the "
            "uniform cell-size ratio a grid-convergence study needs."
        )
    return MeshConfig(
        preset=preset,
        snappy_surface_level=_optional_int(
            data.get("snappy_surface_level"), "mesh.snappy_surface_level"
        ),
        fs_band_cells_per_wavelength=_optional_int(
            data.get("fs_band_cells_per_wavelength"),
            "mesh.fs_band_cells_per_wavelength",
        ),
        boundary_layers=_optional_int(
            data.get("boundary_layers"), "mesh.boundary_layers"
        ),
        h0_ratio_override=h0_ratio_override,
        freeze_levels=freeze_levels,
    )


def _optional_int(value: Any, field_path: str) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{field_path}: must be int, got {value!r}") from e


def _optional_float(value: Any, field_path: str) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{field_path}: must be float, got {value!r}") from e
    if f <= 0:
        raise ConfigError(f"{field_path}: must be > 0, got {f}")
    return f


def check_end_time_multiple(end_time: float, write_interval: float) -> None:
    """Raise :class:`ConfigError` unless ``end_time`` is an integer multiple
    of ``write_interval`` (relative tolerance 1e-9).

    The last field write is at the last multiple of write_interval; an
    end_time between writes leaves no fields at end_time (reconstructPar
    then finds no times). Shared by the config loader and
    :mod:`shipcfd.apply_solver_dicts`.
    """
    n_writes = end_time / write_interval
    if not math.isfinite(n_writes) or abs(n_writes - round(n_writes)) > 1e-9 * n_writes:
        raise ConfigError(
            f"solver.end_time ({end_time:g}) must be an integer multiple of "
            f"solver.write_interval ({write_interval:g}); otherwise the run "
            f"ends between writes and leaves no field output at end_time"
        )


def _parse_solver_config(data: Any, *, solved: bool = False) -> SolverConfig:
    if not isinstance(data, dict):
        raise ConfigError("solver: must be a mapping")
    for k in ("end_time", "write_interval", "n_cores"):
        if k not in data:
            raise ConfigError(f"solver.{k}: required")
    end_time = float(data["end_time"])
    write_interval = float(data["write_interval"])
    n_cores = int(data["n_cores"])
    start_time = float(data.get("start_time", 0.0))
    if end_time <= 0:
        raise ConfigError(f"solver.end_time: must be > 0, got {end_time}")
    if not (math.isfinite(start_time) and 0 <= start_time < end_time):
        raise ConfigError(
            f"solver.start_time: must be in [0, end_time), got {start_time}"
        )
    # One interval is allowed: the count of intervals is compared with a tolerance, since
    # 0.256949 - 0.156949 is 0.09999999999999998 in binary.
    if not (write_interval > 0 and (end_time - start_time) / write_interval >= 1 - 1e-9):
        raise ConfigError(
            f"solver.write_interval: must be in (0, end_time - start_time], " f"got {write_interval}"
        )
    # The saves are counted from the run's start, so for a continuation from a time
    # between two scheduled saves it is the added time that must be whole intervals.
    if start_time:
        added = end_time - start_time
        count = added / write_interval
        if not math.isfinite(count) or abs(count - round(count)) > 1e-9 * count:
            raise ConfigError(
                f"solver.end_time - solver.start_time ({added:g}) must be an integer multiple of "
                f"solver.write_interval ({write_interval:g}); otherwise the run ends between "
                f"writes and leaves no field output at end_time"
            )
    else:
        check_end_time_multiple(end_time, write_interval)
    if n_cores < 1:
        raise ConfigError(f"solver.n_cores: must be >= 1, got {n_cores}")
    solved_with: dict[str, Any] = {}
    if solved:
        for key, value in (
            ("motion_mode", MOTION_MODE),
            ("solver_mode", SOLVER_MODE),
            ("stabilized_turbulence", False),
        ):
            if data.get(key, value) != value:
                solved_with[key] = data[key]
        mode = solved_with.get("solver_mode", SOLVER_MODE)
        if mode not in SOLVED_SOLVER_MODES:
            raise ConfigError(
                f"solver.solver_mode: must be one of {SOLVED_SOLVER_MODES}, got {mode!r}"
            )
        data = {key: value for key, value in data.items() if key not in solved_with}
    motion_mode = data.get("motion_mode", MOTION_MODE)
    if motion_mode != MOTION_MODE:
        raise ConfigError(
            f"solver.motion_mode: must be {MOTION_MODE!r}, since the hull is fixed; "
            f"got {motion_mode!r}"
        )
    solver_mode = data.get("solver_mode", SOLVER_MODE)
    if solver_mode != SOLVER_MODE:
        raise ConfigError(
            f"solver.solver_mode: must be {SOLVER_MODE!r}, since the solve advances in "
            f"physical time; got {solver_mode!r}"
        )
    wave_damping = data.get("wave_damping", True)
    if not isinstance(wave_damping, bool):
        # YAML on/off/true/false all parse to bool; anything else is a typo.
        raise ConfigError(
            f"solver.wave_damping: must be boolean (on/off), " f"got {wave_damping!r}"
        )
    if data.get("stabilized_turbulence", False) is not False:
        raise ConfigError(
            f"solver.stabilized_turbulence: must be off, got {data['stabilized_turbulence']!r}"
        )
    return SolverConfig(
        end_time=end_time,
        write_interval=write_interval,
        n_cores=n_cores,
        start_time=start_time,
        motion_mode=motion_mode,
        solver_mode=solver_mode,
        wave_damping=wave_damping,
        solved_with=solved_with,
    )


def _parse_environment(
    data: Any, base: EnvironmentConfig | None = None
) -> EnvironmentConfig:
    """Cascade: ``data`` (if present) overrides ``base`` overrides
    built-in defaults.
    """
    if base is None:
        base = EnvironmentConfig()
    if data is None:
        return base
    if not isinstance(data, dict):
        raise ConfigError("environment: must be a mapping")
    fields: dict[str, float] = {}
    for key in ("rho_water", "nu_water", "rho_air", "nu_air", "g"):
        if key in data:
            try:
                fields[key] = float(data[key])
            except (TypeError, ValueError) as e:
                raise ConfigError(
                    f"environment.{key}: must be float, got {data[key]!r}"
                ) from e
        else:
            fields[key] = getattr(base, key)
    return EnvironmentConfig(**fields)


def _require_water_props(env: EnvironmentConfig, ctx: str) -> None:
    """Raise ConfigError if rho_water/nu_water are unset on an operative
    environment. No silent physical default — the user must declare the
    water properties for the ship/tank being run.
    """
    for key in ("rho_water", "nu_water"):
        if getattr(env, key) is None:
            raise ConfigError(
                f"{ctx}.{key}: required (no default). Set it under "
                f"'environment' (top-level) or per case. "
                f"e.g. KCS ITTC 15C fresh water nu_water: 1.13902e-6; "
                f"DTC SVA Potsdam nu_water: 1.09e-6"
            )
    # Both resolved (non-None) here: run the warn-only plausibility check
    # and the informational tank-fingerprint echo.
    _check_and_log_water_props(float(env.rho_water), float(env.nu_water), ctx)


def _match_water_fingerprint(rho_water: float, nu_water: float) -> str | None:
    """Return a known towing-tank label if (rho, nu) matches an entry of
    :data:`KNOWN_WATER_FINGERPRINTS` within :data:`WATER_FINGERPRINT_TOL`
    (fractional) on EACH of rho and nu, else ``None``.

    Both quantities must match: two tanks can have densities within the
    tolerance and different viscosities.
    """
    for (rho_ref, nu_ref), name in KNOWN_WATER_FINGERPRINTS.items():
        if (
            abs(rho_water - rho_ref) <= WATER_FINGERPRINT_TOL * rho_ref
            and abs(nu_water - nu_ref) <= WATER_FINGERPRINT_TOL * nu_ref
        ):
            return name
    return None


def _check_and_log_water_props(rho_water: float, nu_water: float, ctx: str) -> None:
    """Warn-only plausibility check + informational fingerprint echo for
    resolved water properties. Never raises — these are sanity aids, not
    gates (cf. :func:`_require_water_props`, which gates on None).
    """
    rho_lo, rho_hi = RHO_WATER_PLAUSIBLE
    if not (rho_lo <= rho_water <= rho_hi):
        logger.warning(
            "%s.rho_water=%g kg/m^3 outside plausible range [%g, %g] "
            "(fresh/towing-tank water ~5-30 C); check the value",
            ctx,
            rho_water,
            rho_lo,
            rho_hi,
        )
    nu_lo, nu_hi = NU_WATER_PLAUSIBLE
    if not (nu_lo <= nu_water <= nu_hi):
        logger.warning(
            "%s.nu_water=%g m^2/s outside plausible range [%g, %g] "
            "(fresh/towing-tank water ~5-30 C); check the value",
            ctx,
            nu_water,
            nu_lo,
            nu_hi,
        )
    name = _match_water_fingerprint(rho_water, nu_water)
    if name is not None:
        logger.info(
            "water properties: rho=%g, nu=%g (matches %s)",
            rho_water,
            nu_water,
            name,
        )
    else:
        logger.info(
            "water properties: rho=%g, nu=%g (no known tank fingerprint)",
            rho_water,
            nu_water,
        )


def _parse_validation(
    data: dict, config_dir: Path, top_env: EnvironmentConfig
) -> ValidationConfig:
    if "cases" not in data:
        raise ConfigError("cases: required for validation mode")
    cases_raw = data["cases"]
    if not isinstance(cases_raw, list) or not cases_raw:
        raise ConfigError("cases: must be a non-empty list")

    default_tol = float(data.get("default_tolerance_pct", DEFAULT_TOLERANCE_PCT))
    output_dir = Path(data.get("output_dir", DEFAULT_OUTPUT_DIR))

    cases = [
        _parse_validation_case(c, i, config_dir, top_env, default_tol)
        for i, c in enumerate(cases_raw)
    ]
    return ValidationConfig(
        cases=cases,
        default_tolerance_pct=default_tol,
        output_dir=output_dir,
    )


def _parse_validation_case(
    data: Any,
    idx: int,
    config_dir: Path,
    top_env: EnvironmentConfig,
    default_tol: float,
) -> ValidationCase:
    fp = f"cases[{idx}]"
    if not isinstance(data, dict):
        raise ConfigError(f"{fp}: must be a mapping")

    case_id = data.get("case_id")
    if not case_id or not isinstance(case_id, str):
        raise ConfigError(f"{fp}.case_id: required (non-empty string)")
    if " " in case_id or "/" in case_id:
        raise ConfigError(f"{fp}.case_id: no spaces or slashes, got {case_id!r}")

    if "stl_path" not in data:
        raise ConfigError(f"{fp}.stl_path: required")
    stl_path = _resolve_path(data["stl_path"], config_dir)
    if not stl_path.is_file():
        raise ConfigError(f"{fp}.stl_path: file not found: {stl_path}")
    if stl_path.suffix.lower() not in (".stl", ".obj"):
        raise ConfigError(
            f"{fp}.stl_path: must be an .stl or .obj file, got {stl_path.name!r}"
        )

    if "scale_factor" not in data:
        raise ConfigError(f"{fp}.scale_factor: required")
    scale_factor = float(data["scale_factor"])
    if not (0 < scale_factor <= 1):
        raise ConfigError(f"{fp}.scale_factor: must be in (0, 1], got {scale_factor}")

    if "particulars" not in data:
        raise ConfigError(f"{fp}.particulars: required")
    particulars = _parse_particulars(data["particulars"], f"{fp}.particulars")

    if "fn_sweep" not in data:
        raise ConfigError(f"{fp}.fn_sweep: required")
    fn_sweep = [float(x) for x in data["fn_sweep"]]
    _warn_fn_above_validated(fn_sweep, fp)

    if "experimental" not in data:
        raise ConfigError(f"{fp}.experimental: required")
    experimental = _parse_experimental(data["experimental"], f"{fp}.experimental")

    _validate_fn_sweep_validation(fn_sweep, experimental, fp)

    tolerance_pct = float(data.get("tolerance_pct", default_tol))
    form_factor = float(data.get("form_factor", 0.0))
    environment = _parse_environment(data.get("environment"), base=top_env)
    _require_water_props(environment, f"{fp}.environment")

    stl_orientation = data.get("stl_orientation", DEFAULT_STL_ORIENTATION)
    if stl_orientation not in VALID_STL_ORIENTATIONS:
        raise ConfigError(
            f"{fp}.stl_orientation: must be one of "
            f"{VALID_STL_ORIENTATIONS}, got {stl_orientation!r}"
        )

    return ValidationCase(
        case_id=case_id,
        stl_path=stl_path,
        scale_factor=scale_factor,
        particulars=particulars,
        fn_sweep=fn_sweep,
        experimental=experimental,
        environment=environment,
        tolerance_pct=tolerance_pct,
        form_factor=form_factor,
        stl_orientation=stl_orientation,
    )


def _parse_particulars(data: Any, field_path: str) -> ParticularsDeclared:
    if not isinstance(data, dict):
        raise ConfigError(f"{field_path}: must be a mapping")
    for k in ("L_pp", "B", "T", "nabla", "S"):
        if k not in data:
            raise ConfigError(f"{field_path}.{k}: required")
    return ParticularsDeclared(
        L_pp=float(data["L_pp"]),
        B=float(data["B"]),
        T=float(data["T"]),
        nabla=float(data["nabla"]),
        S=float(data["S"]),
        LCG=float(data["LCG"]) if "LCG" in data else None,
        LCB_pct=float(data["LCB_pct"]) if "LCB_pct" in data else None,
        VCB=float(data["VCB"]) if "VCB" in data else None,
    )


def _parse_experimental(data: Any, field_path: str) -> list[ExperimentalPoint]:
    if not isinstance(data, list):
        raise ConfigError(f"{field_path}: must be a list")
    out: list[ExperimentalPoint] = []
    for i, entry in enumerate(data):
        fp = f"{field_path}[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{fp}: must be a mapping")
        if "Fn" not in entry:
            raise ConfigError(f"{fp}.Fn: required")
        if "C_T_e3" not in entry:
            raise ConfigError(f"{fp}.C_T_e3: required")
        out.append(
            ExperimentalPoint(
                Fn=float(entry["Fn"]),
                C_T_e3=float(entry["C_T_e3"]),
                R_T_N=float(entry["R_T_N"]) if "R_T_N" in entry else None,
            )
        )
    return out


def _warn_fn_above_validated(fn_sweep: list[float], field_path: str) -> None:
    """Warn-only: name every Fn above :data:`VALIDATED_FN_MAX`. Never raises."""
    above = sorted(fn for fn in fn_sweep if fn > VALIDATED_FN_MAX)
    if above:
        logger.warning(
            "%s.fn_sweep: Fn %s above %g, the highest Froude number at which "
            "this tool's archived runs were compared with measurements; "
            "time-domain results there are an extrapolation",
            field_path,
            ", ".join(f"{fn:g}" for fn in above),
            VALIDATED_FN_MAX,
        )


def _validate_fn_sweep_validation(
    fns: list[float],
    experimental: list[ExperimentalPoint],
    field_path: str,
) -> None:
    if len(fns) != len(experimental):
        raise ConfigError(
            f"{field_path}: len(fn_sweep)={len(fns)} != "
            f"len(experimental)={len(experimental)}"
        )
    fn_set = set(fns)
    exp_set = {p.Fn for p in experimental}
    if fn_set != exp_set:
        raise ConfigError(
            f"{field_path}: fn_sweep and experimental Fns don't match: "
            f"fn_sweep={sorted(fn_set)}, experimental={sorted(exp_set)}"
        )


# ---------------------- Prediction mode ----------------------------

PREDICTION_PARTICULAR_KEYS = (
    "L_pp", "T", "nabla", "B", "S", "LCG", "LCB_pct", "VCB",
)


def _parse_prediction(
    data: dict, config_dir: Path, top_env: EnvironmentConfig
) -> PredictionConfig:
    if "cases" not in data:
        raise ConfigError("cases: required for prediction mode")
    cases_raw = data["cases"]
    if not isinstance(cases_raw, list) or not cases_raw:
        raise ConfigError("cases: must be a non-empty list")

    default_tol = float(data.get("default_tolerance_pct", DEFAULT_TOLERANCE_PCT))
    output_dir = Path(data.get("output_dir", DEFAULT_OUTPUT_DIR))
    cases = [
        _parse_prediction_case(c, i, config_dir, top_env, default_tol)
        for i, c in enumerate(cases_raw)
    ]
    ids = [c.case_id for c in cases]
    if len(ids) != len(set(ids)):
        raise ConfigError("cases: duplicate case_id")
    return PredictionConfig(
        cases=cases, default_tolerance_pct=default_tol, output_dir=output_dir
    )


def _parse_prediction_case(
    data: Any,
    idx: int,
    config_dir: Path,
    top_env: EnvironmentConfig,
    default_tol: float,
) -> PredictionCase:
    fp = f"cases[{idx}]"
    if not isinstance(data, dict):
        raise ConfigError(f"{fp}: must be a mapping")

    case_id = data.get("case_id")
    if not case_id or not isinstance(case_id, str):
        raise ConfigError(f"{fp}.case_id: required (non-empty string)")
    if " " in case_id or "/" in case_id:
        raise ConfigError(f"{fp}.case_id: no spaces or slashes, got {case_id!r}")

    if "stl_path" not in data:
        raise ConfigError(f"{fp}.stl_path: required")
    stl_path = _resolve_path(data["stl_path"], config_dir)
    if not stl_path.is_file():
        raise ConfigError(f"{fp}.stl_path: file not found: {stl_path}")
    if stl_path.suffix.lower() not in (".stl", ".obj"):
        raise ConfigError(
            f"{fp}.stl_path: must be an .stl or .obj file, got {stl_path.name!r}"
        )

    if "scale_factor" not in data:
        raise ConfigError(f"{fp}.scale_factor: required")
    scale_factor = float(data["scale_factor"])
    if not (0 < scale_factor <= 1):
        raise ConfigError(f"{fp}.scale_factor: must be in (0, 1], got {scale_factor}")

    particulars = _parse_partial_particulars(
        data.get("particulars"), f"{fp}.particulars"
    )

    if "fn_sweep" not in data:
        raise ConfigError(f"{fp}.fn_sweep: required")
    if not isinstance(data["fn_sweep"], list) or not data["fn_sweep"]:
        raise ConfigError(f"{fp}.fn_sweep: must be a non-empty list")
    fn_sweep = [float(x) for x in data["fn_sweep"]]
    if len(fn_sweep) != len(set(fn_sweep)):
        raise ConfigError(f"{fp}.fn_sweep: duplicate Fn values not allowed")
    for i, fn in enumerate(fn_sweep):
        if fn <= 0:
            raise ConfigError(f"{fp}.fn_sweep[{i}]: must be > 0, got {fn}")
    _warn_fn_above_validated(fn_sweep, fp)

    experimental: list[ExperimentalPoint] = []
    if data.get("experimental") is not None:
        experimental = _parse_experimental(
            data["experimental"], f"{fp}.experimental"
        )
        exp_fns = [p.Fn for p in experimental]
        if len(exp_fns) != len(set(exp_fns)):
            raise ConfigError(f"{fp}.experimental: duplicate Fn values")
        extra = sorted(set(exp_fns) - set(fn_sweep))
        if extra:
            raise ConfigError(
                f"{fp}.experimental: Fn {extra} not in fn_sweep={sorted(fn_sweep)}"
            )

    tolerance_pct = float(data.get("tolerance_pct", default_tol))
    form_factor = float(data.get("form_factor", 0.0))
    environment = _parse_environment(data.get("environment"), base=top_env)
    _require_water_props(environment, f"{fp}.environment")

    stl_orientation = data.get("stl_orientation", DEFAULT_STL_ORIENTATION)
    if stl_orientation not in VALID_STL_ORIENTATIONS:
        raise ConfigError(
            f"{fp}.stl_orientation: must be one of "
            f"{VALID_STL_ORIENTATIONS}, got {stl_orientation!r}"
        )
    orientation_check = data.get("orientation_check", True)
    if not isinstance(orientation_check, bool):
        raise ConfigError(
            f"{fp}.orientation_check: must be true or false, "
            f"got {orientation_check!r}"
        )
    keel_to_z0 = data.get("keel_to_z0", False)
    if not isinstance(keel_to_z0, bool):
        raise ConfigError(
            f"{fp}.keel_to_z0: must be true or false, got {keel_to_z0!r}"
        )

    return PredictionCase(
        case_id=case_id,
        stl_path=stl_path,
        scale_factor=scale_factor,
        particulars=particulars,
        fn_sweep=fn_sweep,
        experimental=experimental,
        environment=environment,
        tolerance_pct=tolerance_pct,
        form_factor=form_factor,
        stl_orientation=stl_orientation,
        orientation_check=orientation_check,
        keel_to_z0=keel_to_z0,
    )


def _parse_partial_particulars(data: Any, field_path: str) -> ParticularsPartial:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{field_path}: must be a mapping")
    unknown = sorted(set(data) - set(PREDICTION_PARTICULAR_KEYS))
    if unknown:
        raise ConfigError(
            f"{field_path}: unknown key(s) {unknown}; allowed: "
            f"{list(PREDICTION_PARTICULAR_KEYS)}"
        )
    values: dict[str, float] = {}
    for k in PREDICTION_PARTICULAR_KEYS:
        if data.get(k) is None:
            continue
        values[k] = float(data[k])
        if k in ("L_pp", "T", "nabla", "B", "S") and values[k] <= 0:
            raise ConfigError(f"{field_path}.{k}: must be > 0, got {values[k]}")
    if "T" not in values and "nabla" not in values:
        raise ConfigError(
            f"{field_path}: give the draught T, the displacement nabla, or "
            f"both (model scale, i.e. after scale_factor); neither was given"
        )
    return ParticularsPartial(**values)
