# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Single-writer preparation revisions, using the recorded-run backend."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import math
import os
import re
import shutil
import threading
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from shipcfd import animation_frames
from shipcfd import methods as calculation_methods
from shipcfd.gui.assets import STATIC
from shipcfd.mesh_gate import MESH_YPLUS_BAND
from shipcfd.resources import available_resources
from shipcfd.run_record import (
    _atomic_write,
    _json_bytes,
    _owned,
    load_run_record,
    prepare_run,
    surfaces_every_save,
)
from shipcfd.scope import CONFIG_HEADER
from shipcfd.transfer_storage import cleanup_transfer_staging, private_directory_tree
from shipcfd.water_properties import water_properties_from_input

MAX_HULL = 64 * 1024 * 1024
FIELDS = {
    "filename",
    "units_to_metres",
    "scale_denominator",
    "orientation",
    "draught",
    "length",
    "rho",
    "nu",
    "fn_sweep",
    "mesh_preset",
    "n_cores",
    "end_time",
    "write_interval",
}
OPTIONAL_FIELDS = {
    "method",
    "trust_declared_orientation",
    "keel_to_z0",
    "process_mode",
    "hull_base64",
    "hull_upload_id",
    "volume",
    "speed_unit",
    "area",
    "beam",
    "form_factor",
    "water_type",
    "water_temperature_c",
    "case_name",
    "surfaces_every_save",
    "animation_frames",
    # A continuation's saved time: its saves are counted from it. It belongs to that
    # one solver version and is left out wherever saved input starts a new solve.
    "start_time",
}
# A name the user gives a case. It names the case's browsing folder, so it starts with a letter, uses
# only characters that are safe in Windows and Linux folder names and leaves room for a speed suffix.
CASE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{0,63}")
WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
SOLVE_MESH_PRESET = "fine-fs-coarse"
SOLVE_MESH_PRESETS = {SOLVE_MESH_PRESET, "extra-fine"}
PREPARATION_PRESETS = {*SOLVE_MESH_PRESETS, "coarse"}
LEGACY_PRESETS = {"medium", "medium-fine", "fine"}


class InputError(ValueError):
    """A preparation request cannot be accepted."""


class Conflict(InputError):
    """Stale tab, duplicate request mismatch or an occupied workspace."""


def _identifier(value):
    if not isinstance(value, str) or len(value) != 32:
        raise InputError("Invalid revision or request ID")
    try:
        if uuid.UUID(value).hex != value:
            raise ValueError
    except ValueError as exc:
        raise InputError("Invalid revision or request ID") from exc
    return value


def _finite(value):
    if type(value) not in (float, int):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _positive(data, name):
    value = data[name]
    if not _finite(value) or value <= 0:
        raise InputError(f"{name}: expected a finite positive number")
    return value


def config_from_input(data, *, workspace_path=None, allow_legacy_mesh=False, resource_info=None, continued_from=None):
    """Map a deliberately small, explicit GUI form to schema 2.

    ``start_time`` is accepted only with ``continued_from``, the verified saved time of the
    continuation being prepared, and only equal to it; every other preparation starts at 0 s.
    """
    if (
        not isinstance(data, dict)
        or not FIELDS.issubset(data)
        or set(data) - FIELDS - OPTIONAL_FIELDS
    ):
        raise InputError("Unsupported or missing input fields")
    # The calculation method. An input that names none is one of the
    # time-domain method, as every input was before the tool had methods.
    # Whether the method can be run is checked where cases are prepared (``Workspace.prepare``):
    # the hull and the condition of any method can be checked here.
    try:
        calculation_methods.checked(data.get("method"))
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    name = data["filename"]
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 200
        or "/" in name
        or "\\" in name
        or any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in name)
        or Path(name).suffix.lower() not in {".obj", ".stl"}
    ):
        raise InputError("filename: expected an STL/OBJ basename")
    if ("hull_base64" in data) == ("hull_upload_id" in data):
        raise InputError("Provide exactly one uploaded hull or legacy hull encoding")
    if "hull_upload_id" in data:
        if workspace_path is None:
            raise InputError("Uploaded hull requires its original workspace")
        from shipcfd.gui.uploads import resolve_upload

        try:
            hull = resolve_upload(
                workspace_path, data["hull_upload_id"], name
            ).read_bytes()
        except (OSError, ValueError) as exc:
            raise InputError(str(exc)) from exc
    else:
        encoded = data["hull_base64"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_HULL + 2) // 3):
            raise InputError("Hull exceeds the 64 MiB upload limit")
        try:
            hull = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InputError("Invalid hull encoding") from exc
    if not hull or len(hull) > MAX_HULL:
        raise InputError("Hull must contain between 1 byte and 64 MiB")
    unit = _positive(data, "units_to_metres")
    denominator = _positive(data, "scale_denominator")
    if unit not in (1, 0.001, 0.01) or denominator < 1:
        raise InputError("Unsupported unit or model scale")
    if data["orientation"] not in ("bow_at_x0_aft", "bow_at_xLpp_fwd"):
        raise InputError("Unsupported bow direction")
    if type(data.get("trust_declared_orientation", False)) is not bool:
        raise InputError("trust_declared_orientation: expected true or false")
    if type(data.get("keel_to_z0", False)) is not bool:
        raise InputError("keel_to_z0: expected true or false")
    presets = PREPARATION_PRESETS | (LEGACY_PRESETS if allow_legacy_mesh else set())
    if not isinstance(data["mesh_preset"], str) or data["mesh_preset"] not in presets:
        raise InputError(
            "Use Fine or Extra fine for resistance runs, "
            "or coarse for a geometry check that cannot be solved"
        )
    for field in ("rho", "nu", "end_time", "write_interval"):
        _positive(data, field)
    try:
        properties = water_properties_from_input(data)
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    if data["draught"] is None and data.get("volume") is None:
        raise InputError("Enter draught or displaced volume at simulated scale")
    if data["draught"] is not None:
        _positive(data, "draught")
    if data.get("volume") is not None:
        _positive(data, "volume")
    if data.get("speed_unit", "fn") not in {"fn", "m/s"}:
        raise InputError("Unsupported speed unit")
    cores = data["n_cores"]
    if type(cores) is not int or not 1 <= cores <= 256:
        raise InputError("n_cores: expected an integer from 1 to 256")
    mode = data.get("process_mode", "manual")
    if not isinstance(mode, str) or mode not in {"automatic", "manual"}:
        raise InputError("process_mode: choose automatic or manual")
    if mode == "automatic":
        cores = (resource_info if resource_info is not None else available_resources())["default_processes"]
        if type(cores) is not int or not 1 <= cores <= 256:
            raise InputError("Automatic resource detection returned an invalid process count")
    start = data.get("start_time", 0)
    if "start_time" in data and (continued_from is None or start != continued_from):
        raise InputError("start_time is set only for a continuation, to its verified saved time")
    if type(start) not in (int, float) or not math.isfinite(start) or not 0 <= start < data["end_time"]:
        raise InputError("start_time: expected a saved time before end_time")
    # One interval is allowed: 0.256949 - 0.156949 is 0.09999999999999998 in binary, so the
    # count of intervals is compared with a tolerance, as config.py compares it.
    if (data["end_time"] - start) / data["write_interval"] < 1 - 1e-9:
        raise InputError("write_interval cannot exceed the simulated time")
    sweep = data["fn_sweep"]
    if (
        not isinstance(sweep, list)
        or not 1 <= len(sweep) <= 12
        or any(not _finite(v) or v <= 0 for v in sweep)
        or len(set(sweep)) != len(sweep)
    ):
        raise InputError("fn_sweep: expected 1–12 unique finite positive values")
    particulars = {}
    if data["draught"] is not None:
        particulars["T"] = data["draught"]
    if data.get("volume") is not None:
        particulars["nabla"] = data["volume"]
    for field, key in (("area", "S"), ("beam", "B")):
        if data.get(field) is not None:
            particulars[key] = _positive(data, field)
    if data.get("form_factor") is not None and (
        not _finite(data["form_factor"]) or data["form_factor"] < 0
    ):
        raise InputError("Form factor must be finite and nonnegative")
    if data["length"] is not None:
        particulars["L_pp"] = _positive(data, "length")
    if "case_name" in data:
        _case_name(data["case_name"])
    for choice in ("surfaces_every_save", "animation_frames"):
        if choice in data and type(data[choice]) is not bool:
            raise InputError(f"{choice}: expected true or false")
    config = {
        "schema_version": 2,
        "mode": "prediction",
        "environment": {"rho_water": properties["rho"], "nu_water": properties["nu"]},
        "mesh": {"preset": data["mesh_preset"]},
        "solver": {
            "n_cores": cores,
            "end_time": data["end_time"],
            "write_interval": data["write_interval"],
            **({"start_time": data["start_time"]} if "start_time" in data else {}),
            "motion_mode": "fixed",
            "solver_mode": "time_accurate",
            "wave_damping": True,
            "stabilized_turbulence": False,
        },
        "cases": [
            {
                "case_id": "hull",
                "stl_path": "hull" + Path(name).suffix.lower(),
                "scale_factor": unit / denominator,
                "stl_orientation": data["orientation"],
                "particulars": particulars,
                "fn_sweep": sweep,
            }
        ],
    }
    # A fore/aft-symmetric analytic fixture cannot pass the asymmetric bow
    # discriminator. Exempt only these exact shipped bytes, never a filename
    # or a user-supplied "example" flag. Other imports retain the check unless
    # the user explicitly elects to trust their declared direction. This is
    # the existing prediction-mode option, not an inferred geometry approval.
    if data.get("trust_declared_orientation", False) or hull == (STATIC / "wigley-example.obj").read_bytes():
        config["cases"][0]["orientation_check"] = False
    # The hull is used with its lowest point at z = 0 only when the user chose so.
    if data.get("keel_to_z0", False):
        config["cases"][0]["keel_to_z0"] = True
    if data.get("form_factor") is not None:
        config["cases"][0]["form_factor"] = data["form_factor"]
    return hull, config


def _count_name(counters, name):
    """Keep automatic numbering past a name that ends in an underscore and a number."""
    prefix, _, counter = name.rpartition("_")
    if prefix and counter.isascii() and counter.isdigit():
        counters[prefix] = max(counters.get(prefix, 0), int(counter))


def _summary(run, path, root):
    m = run.manifest
    # Keep every 1.x preparation byte-compatible. Only Quick adds these identities.
    quick = getattr(run, "method", None) == calculation_methods.QUICK_ESTIMATE
    return {
        **({"method": run.method, "recipe_id": run.quick["recipe_id"],
            "prepared_hull_sha256": run.quick["prepared_hull_sha256"],
            "declared_iterations": run.quick["declared_iterations"]} if quick else {}),
        "run_id": run.data["run_id"],
        "Fn": run.spec.Fn,
        "Fn_max": run.spec.Fn_max,
        "U": m.U_inlet,
        "length": m.L_pp_used,
        "length_basis": m.length_basis,
        "draught": m.T_computed,
        "area": run.S_used,
        "area_basis": run.S_source,
        "record": path.relative_to(root).as_posix(),
        "input_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "status": "prepared",
        "execution": "not_started",
    }


def _case_name(value):
    if (
        not isinstance(value, str)
        or not CASE_NAME.fullmatch(value)
        or value.endswith(".")
        or value.split(".", 1)[0].casefold() in WINDOWS_RESERVED
    ):
        raise InputError(
            "Case name: up to 64 letters, digits, '_', '.', '+' or '-', starting with a letter"
        )
    return value


def _case_metadata(run, filename, revision, counters, *, case_name=None, several=False, taken=None):
    """Readable identities supplement, and never replace, immutable run IDs.

    A counter is allocated in the published revision-chain order. Legacy
    revisions receive the same label on each open without rewriting their
    original files. Dates come from the frozen UTC creation time, never now().
    A name the user entered is used as it is, followed by the speed when one
    request prepares several speeds. Names never repeat, ignoring case, since
    each names a browsing folder; ``taken`` holds the names already given.
    """
    try:
        created = datetime.fromisoformat(run.data["created_utc"])
        if created.tzinfo is None:
            raise ValueError("missing timezone")
        created = created.astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise InputError("Invalid saved run creation time") from exc
    letters = unicodedata.normalize("NFKD", Path(filename).stem).upper()
    initial = next((letter for letter in letters if "A" <= letter <= "Z"), "H")
    month = (
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    )[created.month - 1]
    taken = set() if taken is None else taken
    if case_name is not None:
        name = _case_name(case_name) + (f"_Fn{run.spec.Fn:.6g}" if several else "")
        if name.casefold() in taken:
            raise InputError(f"Case name {name} is already used in this project. Choose another name.")
        _count_name(counters, name)
    else:
        prefix = f"{initial}_Fn{run.spec.Fn:.6g}_{month}{created.day}"
        counters[prefix] = counters.get(prefix, 0) + 1
        # A name entered earlier may already hold the next automatic name.
        while f"{prefix}_{counters[prefix]}".casefold() in taken:
            counters[prefix] += 1
        name = f"{prefix}_{counters[prefix]}"
    taken.add(name.casefold())
    return {
        "display_name": name,
        "created_at": created.isoformat(),
        "revision": revision,
        "solver_settings": {
            "end_time": run.spec.end_time,
            "write_interval": run.spec.write_interval,
        },
    }


class PreparationWorkspace:
    """Revisions are published only once every requested case is prepared.

    An incomplete revision has no revision.json and is never reported as a
    successful preparation. Published revisions form one parent chain; a
    branching or malformed chain is rejected rather than silently repaired.
    """

    def __init__(self, path):
        try:
            import fcntl
        except ImportError as exc:
            raise InputError("The local service currently requires Linux/WSL2") from exc
        self.path = Path(path).resolve()
        private_directory_tree(self.path)
        self.lock = threading.RLock()
        self._file = (self.path / ".gui-writer.lock").open("a+")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._file.close()
            raise Conflict("This workspace is already open in another service") from exc
        try:
            self.revisions = self.path / "revisions"
            if self.revisions.is_symlink():
                raise InputError("Linked revision paths are not supported")
            private_directory_tree(self.revisions)
            cleanup_transfer_staging(self.path)
            self._reload()
        except Exception:
            self.close()
            raise

    def close(self):
        self._file.close()

    def _reload(self):
        # A committed purge carries only checksummed identities/labels. It
        # authorizes missing run directories without discarding the immutable
        # preparation chain or weakening checks for any surviving case.
        self._tombstones = {}
        for event in self._read_case_events():
            if event.get("action") == "purge":
                for run_id, receipt in event.get("tombstones", {}).items():
                    if run_id in self._tombstones:
                        raise InputError("Duplicate deleted case version")
                    self._tombstones[run_id] = receipt
        children = {}
        self._automatic_resources = {}
        case_names = {}
        for path in self.revisions.glob("*/revision.json"):
            if path.is_symlink() or path.parent.is_symlink():
                raise InputError("Linked revision paths are not supported")
            record = json.loads(path.read_text())
            expected = {
                "schema",
                "revision",
                "parent",
                "request_id",
                "request_sha256",
                "filename",
                "hull_sha256",
                "config_sha256",
                "runs",
            }
            if (
                isinstance(record, dict)
                and record.get("schema") == "shipcfd.gui-revision/3"
            ):
                expected.add("solver_intent")
            if not isinstance(record, dict) or set(record) != expected:
                raise InputError("Unsupported preparation revision")
            if record["schema"] not in {
                "shipcfd.gui-revision/1",
                "shipcfd.gui-revision/2",
                "shipcfd.gui-revision/3",
            }:
                raise InputError("Unsupported preparation revision schema")
            revision = _identifier(record["revision"])
            parent = record["parent"]
            if parent is not None:
                _identifier(parent)
            if revision != path.parent.name or parent in children:
                raise InputError("Preparation revision chain is inconsistent")
            _identifier(record["request_id"])
            if (
                not isinstance(record["runs"], list)
                or not 1 <= len(record["runs"]) <= 12
            ):
                raise InputError("Invalid preparation run list")
            for summary in record["runs"]:
                if not isinstance(summary, dict) or not isinstance(
                    summary.get("record"), str
                ):
                    raise InputError("Invalid preparation summary")
            entered = path.parent / "entered.json"
            config = path.parent / "config.yaml"
            for source, expected_hash in (
                (entered, record["request_sha256"]),
                (config, record["config_sha256"]),
            ):
                if (
                    source.is_symlink()
                    or hashlib.sha256(source.read_bytes()).hexdigest() != expected_hash
                ):
                    raise InputError("Saved preparation revision has changed")
            request = json.loads(entered.read_text())
            if (
                request["request_id"] != record["request_id"]
                or request["expected_revision"] != parent
            ):
                raise InputError("Saved preparation revision identity has changed")
            # A continuation's saved time was checked against its verified checkpoint when it was
            # prepared and adopted (LocalJobs.adopt_continuation); the hashes above keep it.
            hull, expected_config = config_from_input(
                request["input"], workspace_path=self.path, allow_legacy_mesh=True,
                continued_from=request["input"].get("start_time"),
            )
            for run in record["runs"]:
                self._automatic_resources[run["run_id"]] = request["input"].get("process_mode") == "automatic"
            case_names[revision] = request["input"].get("case_name")
            hull_path = path.parent / expected_config["cases"][0]["stl_path"]
            if (
                request["input"]["filename"] != record["filename"]
                or hashlib.sha256(hull).hexdigest() != record["hull_sha256"]
                or hull_path.is_symlink()
                or hull_path.read_bytes() != hull
            ):
                raise InputError("Saved hull has changed")
            children[parent] = record
        self.current = None
        self.requests = {}
        self.runs = []
        while self.current in children:
            record = children.pop(self.current)
            if record["request_id"] in self.requests:
                raise InputError("Duplicate request in preparation history")
            self.current = record["revision"]
            self.requests[record["request_id"]] = record
            self.runs.extend(record["runs"])
        if children:
            raise InputError("Preparation history has a missing parent or cycle")
        self._metadata = {}
        self._surface_flags = {}
        self._legacy_runs = set()
        self._counters = {}
        self._solver_intents = {}
        known_order = {}
        taken = set()
        for revision in self.requests.values():
            for summary in revision["runs"]:
                path = self.path / summary["record"]
                if not path.resolve().is_relative_to(self.path):
                    raise InputError("Recorded preparation escapes workspace")
                run_id = _identifier(summary["run_id"])
                receipt = self._tombstones.get(run_id)
                if receipt is not None:
                    if (
                        not isinstance(receipt, dict)
                        or set(receipt) != {"summary_sha256", "metadata"}
                        or receipt["summary_sha256"]
                        != hashlib.sha256(_json_bytes(summary)).hexdigest()
                        or not isinstance(receipt["metadata"], dict)
                        or set(receipt["metadata"])
                        != {"display_name", "created_at", "revision", "solver_settings"}
                        or receipt["metadata"]["revision"] != revision["revision"]
                        or run_id in self._metadata
                    ):
                        raise InputError(
                            "Deleted case receipt does not match its preparation"
                        )
                    metadata = copy.deepcopy(receipt["metadata"])
                    if (
                        not isinstance(metadata["display_name"], str)
                        or metadata["display_name"].casefold() in taken
                    ):
                        raise InputError(
                            "Deleted case receipt does not match its preparation"
                        )
                    _count_name(self._counters, metadata["display_name"])
                    taken.add(metadata["display_name"].casefold())
                    self._metadata[run_id] = metadata
                    known_order[run_id] = len(known_order)
                    if revision["schema"] == "shipcfd.gui-revision/1":
                        self._legacy_runs.add(run_id)
                    continue
                loaded = load_run_record(path)
                run_id = loaded.data["run_id"]
                if run_id in self._metadata:
                    raise InputError("Duplicate run in preparation history")
                self._metadata[run_id] = _case_metadata(
                    loaded,
                    revision["filename"],
                    revision["revision"],
                    self._counters,
                    **self._entered_name(revision, case_names),
                    taken=taken,
                )
                known_order[run_id] = len(known_order)
                if revision["schema"] == "shipcfd.gui-revision/1":
                    self._legacy_runs.add(run_id)
                self._verified_summary(summary, loaded=loaded)
            if revision["schema"] == "shipcfd.gui-revision/3":
                intent = revision["solver_intent"]
                if (
                    not isinstance(intent, dict)
                    or set(intent) != {"source_run_id", "mode"}
                    or not isinstance(intent["mode"], str)
                    or intent["mode"] not in {"update_current", "create_new"}
                    or len(revision["runs"]) != 1
                ):
                    raise InputError("Invalid saved solver settings intent")
                source = _identifier(intent["source_run_id"])
                target = revision["runs"][0]["run_id"]
                if (
                    source not in known_order
                    or known_order[source] >= known_order[target]
                ):
                    raise InputError(
                        "Solver settings intent refers to an unknown source case"
                    )
                self._solver_intents[target] = {
                    **intent,
                    "request_id": revision["request_id"],
                }
        self._reload_case_catalogue()

    @staticmethod
    def _entered_name(revision, case_names):
        # A solver-settings version keeps its source case's name in the case list; the
        # name copied with the source's inputs is not given to the version itself.
        name = case_names.get(revision["revision"])
        if name is None or revision["schema"] == "shipcfd.gui-revision/3":
            return {}
        return {"case_name": name, "several": len(revision["runs"]) > 1}

    def _catalogue_path(self):
        path = self.path / "case-catalogue.json"
        if path.is_symlink():
            raise InputError("The case catalogue must not be a symbolic link")
        return _owned(self.path, "case-catalogue.json")

    def _read_case_events(self):
        path = self._catalogue_path()
        if not path.exists():
            return []
        data = json.loads(path.read_text())
        if (
            not isinstance(data, dict)
            or set(data) != {"schema", "events"}
            or data["schema"] != "shipcfd.gui-case-catalogue/1"
            or not isinstance(data["events"], list)
        ):
            raise InputError("Unsupported case catalogue")
        previous = None
        for index, event in enumerate(data["events"], 1):
            if (
                not isinstance(event, dict)
                or event.get("seq") != index
                or event.get("previous") != previous
                or event.get("digest")
                != hashlib.sha256(
                    _json_bytes({k: v for k, v in event.items() if k != "digest"})
                ).hexdigest()
            ):
                raise InputError("Case catalogue sequence or checksum has changed")
            previous = event["digest"]
        return data["events"]

    def _reload_case_catalogue(self):
        """Logical cases refer to immutable runs; no input/result is rewritten.

        A solver update adds a version to one visible case. Removing a case
        archives its catalogue entry, retaining every version and shared mesh.
        The atomically replaced, checksum-chained log makes retries durable.
        """
        events = self._read_case_events()
        self._case_events = []
        self._case_requests = {}
        self._case_versions = {r["run_id"]: [r["run_id"]] for r in self.runs}
        self._run_cases = {r["run_id"]: r["run_id"] for r in self.runs}
        self._archived_cases = set()
        self._purged_cases = set()
        self._purge_views = {}
        self._derived_from = {}
        self._pending_case_runs = set(self._solver_intents)
        for event in events:
            self._apply_case_event(event)
        deleted = {v for c in self._purged_cases for v in self._case_versions[c]}
        if deleted != set(self._tombstones):
            raise InputError("Deleted case receipts are inconsistent")

    def _apply_case_event(self, event):
        if (
            not isinstance(event, dict)
            or set(event)
            != (
                {
                    "seq",
                    "previous",
                    "at",
                    "request_id",
                    "request_sha256",
                    "action",
                    "source_run_id",
                    "target_run_id",
                    "digest",
                }
                | (
                    {"tombstones", "view_ids"}
                    if event.get("action") == "purge"
                    else set()
                )
            )
            or event["seq"] != len(self._case_events) + 1
            or event["previous"]
            != (self._case_events[-1]["digest"] if self._case_events else None)
            or hashlib.sha256(
                _json_bytes({k: v for k, v in event.items() if k != "digest"})
            ).hexdigest()
            != event["digest"]
        ):
            raise InputError("Case catalogue sequence or checksum has changed")
        key = _identifier(event["request_id"])
        source = _identifier(event["source_run_id"])
        target = _identifier(event["target_run_id"])
        try:
            timestamp = datetime.fromisoformat(event["at"])
        except (ValueError, TypeError) as exc:
            raise InputError("Invalid case catalogue timestamp") from exc
        if (
            timestamp.tzinfo is None
            or key in self._case_requests
            or not isinstance(event["request_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", event["request_sha256"])
            or source not in self._run_cases
            or target not in self._run_cases
        ):
            raise InputError("Invalid case catalogue identity")
        case_id = self._run_cases[source]
        versions = self._case_versions[case_id]
        if versions[-1] != source:
            raise InputError("Case catalogue refers to an outdated version")
        action = event["action"]
        if case_id in self._purged_cases:
            raise InputError("A permanently deleted case cannot be changed or restored")
        if action in {"update_current", "create_new"}:
            if case_id in self._archived_cases:
                raise InputError("Case catalogue updates an archived case")
            if target != source:
                intent = self._solver_intents.get(target)
                if (
                    self._run_cases[target] != target
                    or self._case_versions[target] != [target]
                    or target in self._archived_cases
                    or self._metadata[source]["revision"]
                    == self._metadata[target]["revision"]
                    or (
                        intent is not None
                        and intent
                        != {"source_run_id": source, "mode": action, "request_id": key}
                    )
                ):
                    raise InputError("Invalid solver version in case catalogue")
                if action == "update_current":
                    del self._case_versions[target]
                    versions.append(target)
                    self._run_cases[target] = case_id
                self._derived_from[target] = source
                self._pending_case_runs.discard(target)
            elif action == "create_new":
                raise InputError("A new case needs a distinct immutable run")
        elif action == "purge":
            if (
                source != target
                or case_id not in self._archived_cases
                or event["tombstones"] != self.deletion_receipts(versions)
            ):
                raise InputError(
                    "Permanent deletion must match every removed case version"
                )
            if not isinstance(event["view_ids"], list) or len(event["view_ids"]) != len(
                set(event["view_ids"])
            ):
                raise InputError("Invalid deleted display cache identities")
            self._purge_views[case_id] = [_identifier(v) for v in event["view_ids"]]
            self._purged_cases.add(case_id)
            self._tombstones.update(copy.deepcopy(event["tombstones"]))
        elif action in {"archive", "restore"}:
            if target != source:
                raise InputError("Invalid archived case reference")
            if action == "archive":
                self._archived_cases.add(case_id)
            else:
                self._archived_cases.discard(case_id)
        else:
            raise InputError("Unsupported case catalogue action")
        self._case_events.append(copy.deepcopy(event))
        self._case_requests[key] = copy.deepcopy(event)

    def case_request(self, request):
        """Return a committed logical-case operation, rejecting reused keys."""
        with self.lock:
            key = _identifier(request["request_id"])
            previous = self._case_requests.get(key)
            if (
                previous is not None
                and previous["request_sha256"]
                != hashlib.sha256(_json_bytes(request)).hexdigest()
            ):
                raise Conflict(
                    "Request ID was already used for a different case action"
                )
            return copy.deepcopy(previous)

    def case_versions(self, run_id, *, current=True, archived=False):
        with self.lock:
            _identifier(run_id)
            if run_id not in self._run_cases:
                raise InputError("Run does not belong to a published preparation")
            if run_id in self._pending_case_runs:
                raise Conflict(
                    "This solver settings update is incomplete; retry its original save request"
                )
            case_id = self._run_cases[run_id]
            if case_id in self._purged_cases:
                raise Conflict(
                    "This case was permanently deleted and cannot be restored"
                )
            versions = self._case_versions[case_id]
            if current and versions[-1] != run_id:
                raise Conflict(
                    "This case has a newer saved version; refresh the case list"
                )
            if not archived and case_id in self._archived_cases:
                raise Conflict("Restore the removed case before changing it")
            return case_id, list(versions)

    def change_case(
        self, request, *, action, source_run_id, target_run_id=None, purge_view_ids=None
    ):
        """Publish a logical-case change after execution inputs are verified."""
        with self.lock:
            previous = self._case_requests.get(request["request_id"])
            digest = hashlib.sha256(_json_bytes(request)).hexdigest()
            if previous is not None:
                if previous["request_sha256"] != digest:
                    raise Conflict(
                        "Request ID was already used for a different case action"
                    )
                return copy.deepcopy(previous)
            event = {
                "seq": len(self._case_events) + 1,
                "previous": self._case_events[-1]["digest"]
                if self._case_events
                else None,
                "at": datetime.now(timezone.utc).isoformat(),
                "request_id": request["request_id"],
                "request_sha256": digest,
                "action": action,
                "source_run_id": source_run_id,
                "target_run_id": target_run_id or source_run_id,
            }
            if action == "purge":
                event["view_ids"] = list(purge_view_ids or [])
                event["tombstones"] = self.deletion_receipts(
                    self._case_versions[self._run_cases[source_run_id]]
                )
            event["digest"] = hashlib.sha256(_json_bytes(event)).hexdigest()
            # Validate before writing, then restore in-memory indices if the
            # atomic replacement fails. Frozen revisions remain untouched.
            self._apply_case_event(event)
            try:
                _atomic_write(
                    self._catalogue_path(),
                    _json_bytes(
                        {
                            "schema": "shipcfd.gui-case-catalogue/1",
                            "events": self._case_events,
                        }
                    ),
                )
            except Exception:
                # A failed write must not authorize missing case files.
                self._tombstones = {
                    r: t
                    for r, t in self._tombstones.items()
                    if r not in event.get("tombstones", {})
                }
                self._reload_case_catalogue()
                raise
            return copy.deepcopy(event)

    def deletion_receipts(self, versions):
        return {
            r["run_id"]: {
                "summary_sha256": hashlib.sha256(_json_bytes(r)).hexdigest(),
                "metadata": copy.deepcopy(self._metadata[r["run_id"]]),
            }
            for r in self.runs
            if r["run_id"] in versions
        }

    def case_names(self):
        """Every name given in this project, including those of deleted cases and of solver versions.

        The interface proposes the next automatic name from these, as preparation would give it.
        """
        with self.lock:
            return sorted({m["display_name"] for m in self._metadata.values()})

    def retained_runs(self):
        return [r for r in self.runs if r["run_id"] not in self._tombstones]

    def _verified_summary(self, summary, *, loaded=None):
        path = self.path / summary["record"]
        if not path.resolve().is_relative_to(self.path):
            raise InputError("Recorded preparation escapes workspace")
        loaded = loaded or load_run_record(path)
        base = _summary(loaded, path, self.path)
        metadata = self._metadata[loaded.data["run_id"]]
        expected = (
            base if loaded.data["run_id"] in self._legacy_runs else {**base, **metadata}
        )
        if summary != expected:
            raise InputError("Recorded preparation or summary has changed")
        # Keep the revision chain readable. Present
        # the solver's actual iteration controls to the page and saved status files.
        if loaded.method == calculation_methods.QUICK_ESTIMATE:
            metadata = {**metadata, "solver_settings": {
                "method": loaded.method,
                "recipe_id": loaded.quick["recipe_id"],
                "iterations": loaded.quick["declared_iterations"],
                "write_interval_iterations": loaded.quick["case"]["recipe"]["write_interval"],
            }}
        return self._with_surface_flag({**base, **metadata})

    def _with_surface_flag(self, summary):
        # Not part of the stored summary, which earlier versions wrote without it: read once from
        # the verified, immutable frozen controlDict.
        # The free-surface frames for an animation are read the same way.
        run_id = summary["run_id"]
        if run_id not in self._surface_flags:
            controls = (self.path / summary["record"]).parent.joinpath("inputs/generated/system/controlDict").read_text(errors="replace")
            self._surface_flags[run_id] = (surfaces_every_save(controls), animation_frames.present(controls))
        surfaces, frames = self._surface_flags[run_id]
        return {**summary, "surfaces_every_save": surfaces, "animation_frames": frames}

    def state(self):
        with self.lock:
            runs = []
            for summary in self.retained_runs():
                verified = self._verified_summary(summary)
                if verified["run_id"] not in self._pending_case_runs:
                    runs.append(verified)
            if not self._case_events:
                return {"revision": self.current, "runs": runs}
            return {
                "revision": self.current,
                "runs": [
                    self._case_summary(r)
                    for r in runs
                    if self._case_versions[self._run_cases[r["run_id"]]][-1]
                    == r["run_id"]
                    and self._run_cases[r["run_id"]] not in self._archived_cases
                ],
                "retained_runs": [self._case_summary(r) for r in runs],
                "archived_cases": [
                    self._case_summary(r)
                    for r in runs
                    if self._case_versions[self._run_cases[r["run_id"]]][-1]
                    == r["run_id"]
                    and self._run_cases[r["run_id"]] in self._archived_cases
                ]
                + self._pending_deletions(),
            }

    def _pending_deletions(self):
        from shipcfd.gui.case_purge import deletion_paths

        pending = []
        for case_id in self._purged_cases:
            if any(p.exists() or p.is_symlink() for p in deletion_paths(self, case_id)):
                run_id = self._case_versions[case_id][-1]
                run = next(r for r in self.runs if r["run_id"] == run_id)
                pending.append(
                    {
                        **self._case_summary({**run, **self._metadata[run_id]}),
                        "deletion_pending": True,
                    }
                )
        return pending

    def _case_summary(self, run):
        run_id = run["run_id"]
        case_id = self._run_cases[run_id]
        versions = self._case_versions[case_id]
        original = self._metadata[case_id]
        return {
            **run,
            "display_name": original["display_name"],
            "created_at": original["created_at"],
            "version_created_at": run["created_at"],
            "case_id": case_id,
            "case_version": versions.index(run_id) + 1,
            "is_current": versions[-1] == run_id,
            "archived": case_id in self._archived_cases,
            **(
                {"derived_from_run_id": self._derived_from[run_id]}
                if run_id in self._derived_from
                else {}
            ),
        }

    def automatic_resources(self, run_id):
        # Solver-settings versions inherit the original choice. Older editors used
        # "manual" internally to preserve the prepared count during version creation.
        while run_id in self._solver_intents:
            run_id = self._solver_intents[run_id]["source_run_id"]
        return self._automatic_resources.get(run_id, False)

    def prepare(self, request, *, selected_speed=None, solver_intent=None, frozen_controls=None, continued_from=None):
        if not isinstance(request, dict) or set(request) != {
            "expected_revision",
            "request_id",
            "input",
        }:
            raise InputError("Unsupported preparation request")
        method = request["input"].get("method") if isinstance(request["input"], dict) else None
        if method == calculation_methods.QUICK_ESTIMATE:
            if solver_intent or continued_from or frozen_controls:
                raise InputError("Quick estimate uses its own iteration settings and starts from a uniform stream.")
            if request["input"].get("mesh_preset") != "fine-fs-coarse":
                raise InputError("Quick estimate requires its fixed mesh recipe.")
        request_id = _identifier(request["request_id"])
        if solver_intent is not None:
            if (
                not isinstance(solver_intent, dict)
                or set(solver_intent) != {"source_run_id", "mode"}
                or not isinstance(solver_intent["mode"], str)
                or solver_intent["mode"] not in {"update_current", "create_new"}
                or selected_speed is None
            ):
                raise InputError("Invalid solver settings preparation intent")
            _identifier(solver_intent["source_run_id"])
        parent = request["expected_revision"]
        if parent is not None:
            _identifier(parent)
        digest = hashlib.sha256(_json_bytes(request)).hexdigest()
        with self.lock:
            prior = self.requests.get(request_id)
            if prior:
                if prior["request_sha256"] != digest:
                    raise Conflict("Request ID was already used for different inputs")
                if prior.get("solver_intent") != solver_intent:
                    raise Conflict(
                        "Request ID was already used for a different case action"
                    )
                return {
                    "revision": prior["revision"],
                    "runs": [
                        self._verified_summary(summary) for summary in prior["runs"]
                    ],
                }
            if parent != self.current:
                raise Conflict(
                    "Setup changed in another tab. Reopen the application before preparing again."
                )
            provider = getattr(self, "resource_provider", None)
            resource_info = provider() if provider and request["input"].get("process_mode") == "automatic" else None
            hull, config = config_from_input(
                request["input"], workspace_path=self.path, resource_info=resource_info,
                continued_from=continued_from if solver_intent else None,
            )
            revision = uuid.uuid4().hex
            directory = self.revisions / revision
            private_directory_tree(directory, exist_ok=False)
            fd = os.open(self.revisions, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                hull_path = directory / config["cases"][0]["stl_path"]
                _atomic_write(hull_path, hull)
                config_path = directory / "config.yaml"
                _atomic_write(
                    config_path, (CONFIG_HEADER + yaml.safe_dump(config, sort_keys=False)).encode()
                )
                _atomic_write(directory / "entered.json", _json_bytes(request))
                if request["input"].get("speed_unit", "fn") == "m/s":
                    from shipcfd.case_builder import _resolve_prediction_geometry
                    from shipcfd.config import load_batch_config
                    from shipcfd.run_case import resolve_case

                    # Geometry resolution does not build a mesh or launch a solver.
                    spec, _, _ = resolve_case(
                        load_batch_config(config_path),
                        "hull",
                        config["cases"][0]["fn_sweep"][0],
                        case_dir=directory / "geometry-check",
                    )
                    length = _resolve_prediction_geometry(spec, hull_path)["L"]
                    config["cases"][0]["fn_sweep"] = [
                        speed / math.sqrt(9.81 * length)
                        for speed in request["input"]["fn_sweep"]
                    ]
                    _atomic_write(
                        config_path, (CONFIG_HEADER + yaml.safe_dump(config, sort_keys=False)).encode()
                    )
                runs = []
                counters = dict(self._counters)
                taken = {m["display_name"].casefold() for m in self._metadata.values()}
                metadata = {}
                speeds = config["cases"][0]["fn_sweep"]
                indices = list(range(len(speeds)))
                if selected_speed is not None:
                    # Keep the original full sweep in the frozen config: its
                    # maximum speed controls mesh sizing. Only create the
                    # selected operating point's solver version.
                    indices = [
                        i for i, speed in enumerate(speeds) if speed == selected_speed
                    ]
                    if len(indices) != 1:
                        raise InputError(
                            "Selected speed is missing from the saved setup"
                        )
                for i in indices:
                    path = prepare_run(
                        config_path,
                        "hull",
                        i,
                        runs_dir=directory / "runs",
                        method=calculation_methods.checked(method),
                        water_properties=water_properties_from_input(request["input"]),
                        # A continuation keeps its source's frozen controls.
                        frozen_controls=frozen_controls if solver_intent else None,
                        continued_from=continued_from if solver_intent else None,
                        surfaces_every_save=request["input"].get("surfaces_every_save") is True,
                        animation=request["input"].get("animation_frames") is True,
                    )
                    run = load_run_record(path)
                    if not solver_intent and method != calculation_methods.QUICK_ESTIMATE:
                        # No new case is saved with a solving mesh that the solve would refuse. This
                        # is the resolved case's own estimate, so it holds whatever the page showed or had not
                        # yet received. Coarse stays available for geometry checks.
                        estimate = run.manifest.domain.yplus_estimate
                        preset = run.spec.mesh_preset
                        if preset in SOLVE_MESH_PRESETS and not MESH_YPLUS_BAND[0] <= estimate <= MESH_YPLUS_BAND[1]:
                            low = estimate < MESH_YPLUS_BAND[0]
                            label = "Extra fine" if preset == "extra-fine" else "Fine"
                            advice = ("Choose Fine, or a scale that gives a longer model." if low and preset == "extra-fine"
                                      else f"Choose a scale that gives a {'longer' if low else 'shorter'} model; 4–7 m is recommended.")
                            raise InputError(
                                f"{label} cannot be solved for this model: estimated y+ {estimate:.1f} is "
                                f"{'below 30' if low else 'above 300'}. {advice} No case was saved."
                            )
                    details = _case_metadata(
                        run,
                        request["input"]["filename"],
                        revision,
                        counters,
                        **(
                            {}
                            if solver_intent or "case_name" not in request["input"]
                            else {
                                "case_name": request["input"]["case_name"],
                                "several": len(indices) > 1,
                            }
                        ),
                        taken=taken,
                    )
                    metadata[run.data["run_id"]] = details
                    runs.append({**_summary(run, path, self.path), **details})
                record = {
                    "schema": "shipcfd.gui-revision/3"
                    if solver_intent
                    else "shipcfd.gui-revision/2",
                    "revision": revision,
                    "parent": parent,
                    "request_id": request_id,
                    "request_sha256": digest,
                    "filename": request["input"]["filename"],
                    "hull_sha256": hashlib.sha256(hull).hexdigest(),
                    "config_sha256": hashlib.sha256(
                        config_path.read_bytes()
                    ).hexdigest(),
                    "runs": runs,
                    **(
                        {"solver_intent": copy.deepcopy(solver_intent)}
                        if solver_intent
                        else {}
                    ),
                }
                _atomic_write(directory / "revision.json", _json_bytes(record))
            except Exception:
                # Only this request's unpublished directory is disposable.
                if not (directory / "revision.json").exists():
                    shutil.rmtree(directory)
                raise
            self.current = revision
            self.requests[request_id] = record
            self.runs.extend(runs)
            self._metadata.update(metadata)
            self._counters = counters
            for run in runs:
                run_id = run["run_id"]
                self._automatic_resources[run_id] = request["input"].get("process_mode") == "automatic"
                self._case_versions[run_id] = [run_id]
                self._run_cases[run_id] = run_id
                if solver_intent:
                    self._solver_intents[run_id] = {
                        **solver_intent,
                        "request_id": request_id,
                    }
                    self._pending_case_runs.add(run_id)
            return {"revision": revision, "runs": [
                self._verified_summary(run) if method == calculation_methods.QUICK_ESTIMATE
                else self._with_surface_flag(run) for run in runs
            ]}
