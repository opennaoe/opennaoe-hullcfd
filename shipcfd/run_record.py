# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Frozen preparation context and diagnostic analyses, without solver launch.

This is the first backend slice for the GUI. It does not record execution
success or implement a job supervisor. Legacy cases are never backfilled.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.metadata
import io
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
import types
import typing
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import numpy as np
import tomllib
import yaml

from shipcfd import NATIVE_BUILD, animation_frames
from shipcfd.case_builder import CaseManifest, CaseSpec
from shipcfd.config import ConfigError, speed_range_note
from shipcfd.scope import CONFIG_HEADER, SCOPE, run_scope
from shipcfd.stl_io import STLIngestionResult

SCHEMA = "shipcfd.resolved-run/1"
RECORD_NAME = "input.json"
_PERPENDICULAR_FIELDS = {"fp_stl", "ap_stl", "L_pp_stl"}
_ROOT_KEYS = {
    "schema",
    "run_id",
    "created_utc",
    "case_dir",
    "selection",
    "spec",
    "manifest",
    "normalization",
    "experimental",
    "inputs",
    "software",
}


# The calculation method of a run. A record that names none is of the
# time-domain method, as every record was before the tool had methods.
TIME_DOMAIN = "time_domain"
QUICK_ESTIMATE = "quick_estimate"
METHOD_KEYS = {"method", "quick_estimate"}


class RunRecordError(ConfigError):
    """A recorded preparation is invalid, incomplete or has changed."""


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _owned(root: Path, value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise RunRecordError("record paths must be relative POSIX paths")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts:
        raise RunRecordError(f"path escapes run directory: {value!r}")
    target = (root / value).resolve()
    if not target.is_relative_to(root.resolve()):
        raise RunRecordError(f"path escapes run directory: {value!r}")
    return target


def _primitive(value, root: Path | None = None):
    """Explicit primitive snapshot; meshes are saved as files, never objects."""
    if dataclasses.is_dataclass(value):
        return {
            f.name: (
                None
                if isinstance(value, STLIngestionResult)
                and f.name in _PERPENDICULAR_FIELDS
                and math.isnan(getattr(value, f.name))
                else _primitive(getattr(value, f.name), root)
            )
            for f in dataclasses.fields(value)
            if not (isinstance(value, STLIngestionResult) and f.name == "mesh")
        }
    if isinstance(value, Path):
        if root is None:
            raise RunRecordError("path without record root")
        return value.resolve().relative_to(root.resolve()).as_posix()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise RunRecordError("record keys must be strings")
        return {k: _primitive(v, root) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_primitive(v, root) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise RunRecordError("nonfinite input or resolved value")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise RunRecordError(f"unsupported record value: {type(value).__name__}")


# Fields added after records of this schema were first written, with the value a record without
# them had: a case saved by an earlier version opens unchanged.
_LATER_FIELDS = {"CaseSpec": {"keel_to_z0": False}}


def _decode(value, expected, root: Path):
    """Validate known dataclass fields into metadata views, not live objects."""
    origin, args = typing.get_origin(expected), typing.get_args(expected)
    if origin in (typing.Union, types.UnionType):
        if value is None and type(None) in args:
            return None
        options = [option for option in args if option is not type(None)]
        if len(options) == 1:
            return _decode(value, options[0], root)
        for option in options:
            try:
                return _decode(value, option, root)
            except RunRecordError:
                pass
        raise RunRecordError(f"value does not match {expected}")
    if origin is typing.Literal:
        if value not in args or type(value) not in {type(a) for a in args}:
            raise RunRecordError(f"unsupported value {value!r}")
        return value
    if dataclasses.is_dataclass(expected):
        fields = {f.name for f in dataclasses.fields(expected)}
        if expected is STLIngestionResult:
            fields.remove("mesh")
        later = _LATER_FIELDS.get(expected.__name__, {})
        if not isinstance(value, dict) or not fields - set(later) <= set(value) <= fields:
            raise RunRecordError(f"invalid fields for {expected.__name__}")
        value = {**{k: v for k, v in later.items() if k not in value}, **value}
        hints = typing.get_type_hints(expected)
        if expected is STLIngestionResult:
            hints.update({key: float | None for key in _PERPENDICULAR_FIELDS})
        return SimpleNamespace(
            **{key: _decode(item, hints[key], root) for key, item in value.items()}
        )
    if origin in (list, tuple):
        if not isinstance(value, list):
            raise RunRecordError("expected array")
        if origin is tuple and len(value) != len(args):
            raise RunRecordError("invalid tuple length")
        return [
            _decode(v, args[0] if origin is list else args[i], root)
            for i, v in enumerate(value)
        ]
    if origin is dict:
        if not isinstance(value, dict):
            raise RunRecordError("expected object")
        return {
            _decode(k, args[0], root): _decode(v, args[1], root)
            for k, v in value.items()
        }
    if expected is Path:
        return _owned(root, value)
    if expected is float and type(value) in (float, int) and math.isfinite(value):
        return float(value)
    if expected in (str, int, bool, type(None)) and type(value) is expected:
        return value
    raise RunRecordError(f"invalid value for {expected}")


def _atomic_write(path: Path, data: bytes) -> None:
    """Caller owns a new directory; commit each file only after syncing it."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def _json_bytes(value) -> bytes:
    return (
        json.dumps(value, allow_nan=False, sort_keys=True, indent=2) + "\n"
    ).encode()


def _copy_input(source: Path, target: Path) -> None:
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())


def _inventory(root: Path, paths) -> list[dict]:
    records = []
    for p in sorted(set(paths)):
        rel = p.relative_to(root).as_posix()
        checked = _owned(root, rel)
        records.append(
            {"path": rel, "sha256": _sha(checked), "size": checked.stat().st_size}
        )
    return records


def application_identity() -> dict:
    """Prefer the version declared by the source tree actually executing."""
    if NATIVE_BUILD:
        release = json.loads((Path(__file__).resolve().parents[1] / "runtime.json").read_bytes())
        if release["schema"] != "hullcfd.runtime/2" or not isinstance(release["version"], str):
            raise RunRecordError("Unrecognized installed CFD runtime")
        return {"name": "shipcfd", "version": release["version"], "version_source": "runtime.json"}
    try:
        project = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        )["project"]
        if project["name"] == "shipcfd" and isinstance(project["version"], str):
            return {
                "name": "shipcfd",
                "version": project["version"],
                "version_source": "pyproject.toml",
            }
    except (OSError, KeyError, ValueError):
        pass
    try:
        return {
            "name": "shipcfd",
            "version": importlib.metadata.version("shipcfd"),
            "version_source": "installed package metadata",
        }
    except importlib.metadata.PackageNotFoundError:
        return {"name": "shipcfd", "version": None, "version_source": "unavailable"}


def software_identity() -> dict:
    """Preparation/analysis identity only; no OpenFOAM execution is claimed."""
    source = Path(__file__).resolve().parents[1]
    paths = [
        p
        for folder in ("shipcfd", "templates", "scripts")
        for p in (source / folder).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.name != ".gitkeep"
    ]
    paths.extend(
        p
        for p in (
            source / "pyproject.toml",
            source / "requirements.txt",
            source / "requirements-runtime.lock",
            source / "requirements-dev.lock",
            source / "runtime.json",
            source / "hullcfd",
        )
        if p.is_file()
    )
    packages = {}
    for name in (
        "numpy",
        "scipy",
        "trimesh",
        "shapely",
        "jinja2",
        "pyyaml",
        "pandas",
        "matplotlib",
        "gsw",
    ):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    import scipy

    builds = io.StringIO()
    with redirect_stdout(builds):
        np.show_config()
        scipy.show_config()
    application = application_identity()
    packages["shipcfd"] = application["version"]
    return {
        "application": application,
        "python": sys.version,
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "packages": packages,
        "numerical_builds": builds.getvalue(),
        "source_files": _inventory(source, paths),
        "solver_runtime": "not launched by this operation",
        "engine_digest": None,
        "engine_digest_status": "unavailable: no simulation-engine image is used; OpenFOAM executables are identified individually when a stage runs",
    }


def _check_config_keys(data: dict) -> None:
    """The recorded adapter rejects settings the legacy parser would ignore."""
    from shipcfd.config import (
        EnvironmentConfig,
        ExperimentalPoint,
        MeshConfig,
        SolverConfig,
    )
    from shipcfd.hydrostatics import ParticularsPartial

    def keys(value, allowed, where):
        if not isinstance(value, dict) or set(value) - set(allowed):
            raise RunRecordError(f"unknown fields or invalid mapping in {where}")

    def names(cls):
        return {f.name for f in dataclasses.fields(cls)}

    keys(
        data,
        {
            "schema_version",
            "mode",
            "mesh",
            "solver",
            "environment",
            "cases",
            "output_dir",
            "default_tolerance_pct",
        },
        "config",
    )
    for key, cls in (
        ("mesh", MeshConfig),
        ("solver", SolverConfig),
        ("environment", EnvironmentConfig),
    ):
        if data.get(key) is not None:
            keys(data[key], names(cls), key)
    if not isinstance(data.get("cases"), list):
        raise RunRecordError("cases must be an array")
    for case in data["cases"]:
        allowed = {
            "case_id",
            "stl_path",
            "scale_factor",
            "particulars",
            "fn_sweep",
            "experimental",
            "environment",
            "tolerance_pct",
            "form_factor",
            "stl_orientation",
        }
        if data.get("mode") == "prediction":
            allowed.update({"orientation_check", "keel_to_z0"})
        keys(case, allowed, "case")
        keys(case.get("particulars", {}), names(ParticularsPartial), "particulars")
        if case.get("environment") is not None:
            keys(case["environment"], names(EnvironmentConfig), "case.environment")
        for point in case.get("experimental") or []:
            keys(point, names(ExperimentalPoint), "experimental")


# The freeSurface function object of controlDict.j2: the hull, free surface and
# centreplane samples, written at the end by default.
_SURFACE_CONTROL = re.compile(r"(\bfreeSurface\s*\{[^{}]*?\bwriteControl\s+)(\w+)(\s*;)")


def surfaces_every_save(text: str) -> bool:
    """Whether a controlDict writes the 3D surfaces at every field save."""
    found = _SURFACE_CONTROL.findall(text)
    return len(found) == 1 and found[0][1] == "writeTime"


def _surfaces_at_every_save(text: str) -> str:
    """Write the 3D surfaces at every field save instead of only at the end."""
    text, count = _SURFACE_CONTROL.subn(
        lambda match: match.group(1) + "writeTime" + match.group(3)
        if match.group(2) == "onEnd" else match.group(0),
        text,
    )
    if count != 1 or not surfaces_every_save(text):
        raise RunRecordError("The 3D surface output control is missing or not unique")
    return text


def _continued_controls(frozen: str, *, end_time: float, write_interval: float, start_time: float | None = None) -> str:
    """The source's frozen controlDict with the new endTime and writeInterval.

    A continuation resumes the source case with its own solver controls; only
    these two values change. They are written as the launched case
    writes them (``solve_resume.continued_controls``), with 15 significant
    digits, and animation frames, where the source saves them, are set for the
    run from the checkpoint at ``start_time`` to the new end time, so
    the record and the case that runs have the same lines.
    """
    from shipcfd.solve_resume import ResumeError, continued_controls

    try:
        return continued_controls(frozen, end_time=end_time, write_interval=write_interval, start_time=start_time)
    except ResumeError as exc:
        raise RunRecordError("Frozen continuation controls are unsupported: " + str(exc)) from exc


def prepare_run(
    config_path: Path,
    case_id: str,
    speed_index: int,
    runs_dir: Path,
    *,
    water_properties: dict | None = None,
    frozen_controls: Path | None = None,
    continued_from: float | None = None,
    surfaces_every_save: bool = False,
    animation: bool = False,
    method: str | None = None,
) -> Path:
    """Build an isolated fixed-attitude case and seal its context; never run it.

    ``frozen_controls`` is the source's frozen ``system/controlDict`` when this
    record continues a saved solution: the record keeps those controls, with
    only the new end time and write interval; ``continued_from`` is the time of
    the checkpoint it runs from. ``surfaces_every_save`` writes the
    hull, free surface and centreplane at every field save; a
    continuation keeps its source's choice with its frozen controls.
    ``animation`` also writes the free surface for an animation over the last
    ten seconds of the solve; a continuation keeps its source's choice.
    ``method`` is ``time_domain`` (the default) or ``quick_estimate``, whose case is the
    double body of :mod:`shipcfd.quick_estimate.case`, solved from the start only.
    """
    from shipcfd.case_builder import build_case, reference_wetted_surface
    from shipcfd.config import load_batch_config
    from shipcfd.run_case import resolve_case

    method = TIME_DOMAIN if method is None else method
    if method not in (TIME_DOMAIN, QUICK_ESTIMATE):
        raise RunRecordError(f"unknown calculation method {method!r}")
    if method == QUICK_ESTIMATE and (frozen_controls is not None or continued_from is not None
                                     or surfaces_every_save or animation):
        raise RunRecordError("A Quick estimate is solved from the start, without saved "
                             "surfaces at every save or an animation")
    config_path = Path(config_path).resolve()
    original = config_path.read_bytes()
    data = yaml.safe_load(original)
    _primitive(data)  # Reject NaN/Infinity before geometry work.
    _check_config_keys(data)
    config = load_batch_config(config_path)
    if config_path.read_bytes() != original:
        raise RunRecordError("configuration changed while being read")
    # A saved time other than 0 s belongs to a continuation and must be its checkpoint's.
    if config.solver.start_time != (continued_from if continued_from is not None else 0.0):
        raise RunRecordError("solver.start_time is set only for a continuation, to its checkpoint time")
    cases = (config.prediction or config.validation).cases
    for values in (config.mesh, config.solver, config.environment):
        _primitive(values)
    for candidate in cases:
        for values in (
            candidate.particulars,
            candidate.environment,
            candidate.fn_sweep,
            candidate.form_factor,
            candidate.tolerance_pct,
            candidate.experimental,
        ):
            _primitive(values)
    case = next((c for c in cases if c.case_id == case_id), None)
    if (
        case is None
        or type(speed_index) is not int
        or not 0 <= speed_index < len(case.fn_sweep)
    ):
        raise RunRecordError("unknown case or invalid speed index")
    run_id = uuid.uuid4().hex
    root = Path(runs_dir).resolve() / run_id
    # Import at call time: transfer_storage uses RunRecordError from this module.
    from shipcfd.transfer_storage import private_directory_tree

    private_directory_tree(root, exist_ok=False)
    software = software_identity()
    inputs = root / "inputs"
    inputs.mkdir()
    source_root = Path(__file__).resolve().parents[1]
    evidence = ("requirements-runtime.lock", "runtime.json" if NATIVE_BUILD else "requirements-dev.lock")
    for name in evidence:
        target = inputs / "software" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_input(source_root / name, target)
        identity = next(
            item for item in software["source_files"] if item["path"] == name
        )
        if hashlib.sha256(target.read_bytes()).hexdigest() != identity["sha256"]:
            raise RunRecordError("Dependency lock changed during preparation")
    _atomic_write(inputs / "original.yaml", original)
    if water_properties is not None:
        if (
            not isinstance(water_properties, dict)
            or water_properties.get("schema") != "shipcfd.water-properties/1"
        ):
            raise RunRecordError("invalid water-property provenance")
        _atomic_write(
            inputs / "water-properties.json", _json_bytes(_primitive(water_properties))
        )
    for index, source in enumerate(cases):
        copied = inputs / "hulls" / str(index) / source.stl_path.name
        copied.parent.mkdir(parents=True)
        _copy_input(source.stl_path, copied)
        data["cases"][index]["stl_path"] = copied.relative_to(inputs).as_posix()
    _atomic_write(
        inputs / "config.yaml",
        (CONFIG_HEADER + yaml.safe_dump(data, sort_keys=False)).encode(),
    )
    frozen = load_batch_config(inputs / "config.yaml")
    spec, experimental, _ = resolve_case(
        frozen,
        case_id,
        case.fn_sweep[speed_index],
        case_dir=root / "case",
    )
    manifest = build_case(spec)
    quick = None
    if method == QUICK_ESTIMATE:
        from shipcfd.quick_estimate import RECIPE_ID
        from shipcfd.quick_estimate.case import ITERATIONS, QuickCaseError, make_double_body

        try:
            domain, quick_case, files = make_double_body(
                spec.case_dir, manifest, mesh_preset=spec.mesh_preset)
        except QuickCaseError as exc:
            raise RunRecordError(str(exc)) from exc
        # The shared builder notes the speeds of the time-domain comparisons. The Quick estimate has
        # its own, which its result states (quick_estimate.estimate).
        speed_note = speed_range_note(spec.Fn)
        manifest = dataclasses.replace(manifest, domain=domain, files_written=files,
                                       notes=[n for n in manifest.notes if n != speed_note])
        quick = {
            "recipe_id": RECIPE_ID,
            "declared_iterations": ITERATIONS,
            "prepared_hull_sha256": _sha(spec.case_dir / "constant/triSurface/hull.stl"),
            "case": quick_case,
        }
    if surfaces_every_save:
        control = spec.case_dir / "system/controlDict"
        control.write_text(_surfaces_at_every_save(control.read_text()))
    if animation:
        control = spec.case_dir / "system/controlDict"
        try:
            control.write_text(animation_frames.add(control.read_text(), spec.end_time))
        except ValueError as exc:
            raise RunRecordError(str(exc)) from exc
    if frozen_controls is not None:
        control = spec.case_dir / "system/controlDict"
        control.write_text(
            _continued_controls(
                Path(frozen_controls).read_text(),
                end_time=spec.end_time,
                write_interval=spec.write_interval,
                start_time=continued_from,
            )
        )
    for path in sorted(spec.case_dir.rglob("*")):
        if path.is_file():
            target = inputs / "generated" / path.relative_to(spec.case_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_input(path, target)
    area, basis = reference_wetted_surface(spec, manifest)
    record = {
        "schema": SCHEMA,
        "run_id": run_id,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "case_dir": "case",
        "selection": {
            "case_id": case_id,
            "speed_index": speed_index,
            "fn_sweep": case.fn_sweep,
        },
        "spec": _primitive(spec, root),
        "manifest": _primitive(manifest, root),
        "normalization": {"S_used": area, "S_source": basis},
        "experimental": _primitive(experimental),
        "inputs": _inventory(root, (p for p in inputs.rglob("*") if p.is_file())),
        "software": software,
        # the scope statement; a record written earlier keeps its own text or none
        "scope": SCOPE,
    }
    if quick is not None:
        record["method"] = QUICK_ESTIMATE
        record["quick_estimate"] = _primitive(quick)
    encoded = _json_bytes(record)
    # Persist copied assets and their directory entries before publishing input.json.
    for directory in [p for p in inputs.rglob("*") if p.is_dir()] + [
        inputs,
        root,
        root.parent,
    ]:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    # The record is the final commit marker; an interrupted preparation has none.
    _atomic_write(
        root / (RECORD_NAME + ".sha256"), hashlib.sha256(encoded).hexdigest().encode()
    )
    _atomic_write(root / RECORD_NAME, encoded)
    load_run_record(root / RECORD_NAME)
    return root / RECORD_NAME


def _record_method(data: dict) -> str:
    """The method of a record, checked: a record naming none is of the time-domain method."""
    if "method" not in data and "quick_estimate" not in data:
        return TIME_DOMAIN
    if data.get("method") != QUICK_ESTIMATE:
        raise RunRecordError("unsupported calculation method in the run record")
    from shipcfd.quick_estimate import RECIPE_ID

    quick = data.get("quick_estimate")
    if (
        not isinstance(quick, dict)
        or set(quick) != {"recipe_id", "declared_iterations", "prepared_hull_sha256", "case"}
        or quick["recipe_id"] != RECIPE_ID
        or type(quick["declared_iterations"]) is not int
        or quick["declared_iterations"] <= 0
        or not isinstance(quick["case"], dict)
        or not re.fullmatch(r"[0-9a-f]{64}", str(quick["prepared_hull_sha256"]))
    ):
        raise RunRecordError("invalid Quick estimate record")
    return QUICK_ESTIMATE


def solve_end(record) -> float:
    """Where the solve of a loaded record ends: the declared iterations of a Quick estimate,
    the end time in seconds of a time-domain run."""
    if getattr(record, "method", TIME_DOMAIN) == QUICK_ESTIMATE:
        return float(record.quick["declared_iterations"])
    return record.spec.end_time


def load_run_record(path: Path) -> SimpleNamespace:
    """Read validated primitive metadata and verify its frozen input files."""
    from shipcfd.config import ExperimentalPoint

    path = Path(path).resolve()
    root = path.parent
    try:
        encoded = path.read_bytes()
        if (
            hashlib.sha256(encoded).hexdigest()
            != path.with_suffix(path.suffix + ".sha256").read_text()
        ):
            raise RunRecordError("run-record checksum mismatch")
        data = json.loads(encoded)
        _primitive(data)
        if (
            not isinstance(data, dict)
            or not _ROOT_KEYS <= set(data) <= _ROOT_KEYS | {"scope"} | METHOD_KEYS
            or data["schema"] != SCHEMA
            or not isinstance(data.get("scope", ""), str)
        ):
            raise RunRecordError("unsupported or malformed run-record schema")
        if (
            not isinstance(data["run_id"], str)
            or uuid.UUID(hex=data["run_id"]).hex != data["run_id"]
        ):
            raise RunRecordError("invalid run identity")
        method = _record_method(data)
        spec = _decode(data["spec"], CaseSpec, root)
        manifest = _decode(data["manifest"], CaseManifest, root)
        missing_perpendiculars = {
            key
            for key in _PERPENDICULAR_FIELDS
            if getattr(manifest.stl_ingestion, key) is None
        }
        if missing_perpendiculars and (
            missing_perpendiculars != _PERPENDICULAR_FIELDS
            or manifest.length_basis != "L_WL"
        ):
            raise RunRecordError("inconsistent unavailable perpendicular metadata")
        selection = data["selection"]
        if not isinstance(selection, dict) or set(selection) != {
            "case_id",
            "speed_index",
            "fn_sweep",
        }:
            raise RunRecordError("invalid speed selection")
        sweep = _decode(selection["fn_sweep"], list[float], root)
        index = selection["speed_index"]
        if (
            type(index) is not int
            or not 0 <= index < len(sweep)
            or spec.Fn != sweep[index]
            or spec.Fn_max != max(sweep)
            or spec.case_id != selection["case_id"]
            or manifest.Fn != spec.Fn
            or manifest.Fn_max != spec.Fn_max
            or manifest.case_id != spec.case_id
        ):
            raise RunRecordError("inconsistent speed or case identity")
        case_dir = _owned(root, data["case_dir"])
        if case_dir != spec.case_dir or case_dir != manifest.case_dir:
            raise RunRecordError("inconsistent case directory")
        n = data["normalization"]
        if set(n) != {"S_used", "S_source"} or n["S_source"] not in {
            "declared",
            "computed",
        }:
            raise RunRecordError("invalid normalization")
        area = _decode(n["S_used"], float, root)
        if (
            min(
                area,
                manifest.L_pp_used,
                manifest.U_inlet,
                manifest.rho_water,
                manifest.nu_water,
            )
            <= 0
        ):
            raise RunRecordError("non-positive normalization value")
        if (
            manifest.solver_mode != "time_accurate"
            or spec.solver_mode != "time_accurate"
            or spec.motion_mode != "fixed"
            or spec.stabilized_turbulence
        ):
            raise RunRecordError("unsupported recorded solver/motion mode")
        for key in ("rho_water", "nu_water", "scale_factor", "mode", "mesh_preset"):
            if getattr(spec, key) != getattr(manifest, key):
                raise RunRecordError(f"inconsistent {key}")
        expected_area = spec.particulars.S
        expected_basis = "declared" if expected_area is not None else "computed"
        if expected_area is None:
            expected_area = manifest.S
        if area != expected_area or n["S_source"] != expected_basis:
            raise RunRecordError("inconsistent reference area")
        if spec.g <= 0 or not math.isclose(
            manifest.U_inlet,
            spec.Fn * math.sqrt(spec.g * manifest.L_pp_used),
            rel_tol=1e-12,
        ):
            raise RunRecordError("inconsistent speed normalization")
        seen = set()
        for f in data["inputs"]:
            if set(f) != {"path", "size", "sha256"} or f["path"] in seen:
                raise RunRecordError("invalid input inventory")
            seen.add(f["path"])
            asset = _owned(root, f["path"])
            if asset.stat().st_size != f["size"] or _sha(asset) != f["sha256"]:
                raise RunRecordError(f"input checksum mismatch: {f['path']}")
        needed = {
            "inputs/config.yaml",
            "inputs/original.yaml",
            "inputs/generated/constant/triSurface/hull.stl",
            spec.stl_path.relative_to(root).as_posix(),
        }
        needed.update(
            (Path("inputs/generated") / p.relative_to(case_dir)).as_posix()
            for p in manifest.files_written
            if p.is_relative_to(case_dir)
        )
        if not needed.issubset(seen):
            raise RunRecordError("required frozen inputs are missing")
        if method == QUICK_ESTIMATE and data["quick_estimate"]["prepared_hull_sha256"] != _sha(
            root / "inputs/generated/constant/triSurface/hull.stl"
        ):
            raise RunRecordError("the prepared hull is not the one the Quick estimate recorded")
        return SimpleNamespace(
            path=path,
            data=data,
            spec=spec,
            manifest=manifest,
            case_dir=case_dir,
            S_used=area,
            S_source=n["S_source"],
            experimental=_decode(data["experimental"], ExperimentalPoint | None, root),
            method=method,
            quick=data.get("quick_estimate"),
        )
    except RunRecordError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RunRecordError(f"invalid run record: {exc}") from exc


def write_record_analysis(
    record_path: Path, t_start: float | None = None, *, include_html=False
) -> Path:
    """Write a fresh diagnostic analysis; never overwrite a previous export."""
    from shipcfd.post import load_histories, post_from_record
    from shipcfd.validation import write_validation_row

    record = load_run_record(record_path)
    root, case_dir = record.path.parent, record.case_dir

    def raw_inventory():
        paths = [p for p in (case_dir / "postProcessing").rglob("*") if p.is_file()]
        paths.extend(p for p in case_dir.glob("log.*") if p.is_file())
        return _inventory(root, paths)

    input_hash = _sha(record.path)
    raw = raw_inventory()
    run = post_from_record(record.path, t_start)
    analysis_id = uuid.uuid4().hex
    out = root / "analyses" / analysis_id
    out.mkdir(parents=True, exist_ok=False)
    try:
        exp = run.experimental
        write_validation_row(
            manifest=run.manifest,
            post=run.post,
            experimental_C_T=exp.C_T_e3 / 1000 if exp else None,
            experimental_R_T_N=exp.R_T_N if exp else None,
            tolerance_pct=run.spec.tolerance_pct,
            output_csv=out / "results.csv",
            run_seconds=float("nan"),
            form_factor=run.form_factor,
            S_used=run.S_used,
            S_source=run.S_source,
            exact_fn=True,
        )
        if include_html:
            from shipcfd.report import render_html

            _atomic_write(
                out / "report.html",
                render_html(
                    run,
                    load_histories(case_dir),
                    case_dir,
                    t_start,
                    run_record=record.data,
                ).encode(),
            )
        if raw_inventory() != raw or _sha(record.path) != input_hash:
            raise RunRecordError(
                "record or raw outputs changed during analysis; try after the run stops"
            )
        load_run_record(record.path)  # Frozen assets must also remain intact.
        metadata = {
            "schema": "shipcfd.diagnostic-analysis/1",
            "analysis_id": analysis_id,
            "run_id": record.data["run_id"],
            "input_sha256": input_hash,
            "execution_status": "unverified",
            "Fn": run.fn,
            "requested_start_s": t_start,
            "actual_start_s": run.post.averaging_window_start,
            "actual_end_s": run.post.averaging_window_end,
            "force_samples": run.post.n_samples_force,
            "raw_inputs": raw,
            "artifacts": _inventory(out, (p for p in out.iterdir() if p.is_file())),
            "software": software_identity(),
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "scope": SCOPE,
            "run_scope": run_scope(record.data),  # the run's own statement, or None if its record has none
        }
        _atomic_write(out / "analysis.json", _json_bytes(metadata))
        return out
    except Exception:
        # This directory was exclusively allocated above and contains only this export.
        shutil.rmtree(out)
        raise


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--case-id", required=True)
    parser.add_argument(
        "--speed-index",
        type=int,
        required=True,
        help="Zero-based index in the saved Fn sweep",
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    args = parser.parse_args(argv)
    try:
        record = prepare_run(
            Path(args.config), args.case_id, args.speed_index, args.runs_dir
        )
    except (ConfigError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"preparation failed: {exc}", file=sys.stderr)
        return 1
    print(record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
