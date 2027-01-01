# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Small project documents refer to retained, installation-owned case data.

Opening a document never trusts its execution status, launches work, moves case
folders or imports a server path. The queue remains the authority for progress.
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from datetime import datetime, timezone

from shipcfd.gui.drafts import input_draft, validate_draft
from shipcfd.gui.workspace import Conflict, InputError, _identifier, config_from_input
from shipcfd.run_record import _atomic_write, _json_bytes, _owned, load_run_record
from shipcfd.scope import SCOPE

GROUPS = {
    "setup": {
        "method",
        "filename",
        "hull_base64",
        "hull_upload_id",
        "units_to_metres",
        "scale_denominator",
        "orientation",
        "trust_declared_orientation",
        "keel_to_z0",
        "draught",
        "volume",
        "length",
        "rho",
        "nu",
        "water_type",
        "water_temperature_c",
        "fn_sweep",
        "speed_unit",
        "area",
        "beam",
        "form_factor",
    },
    "mesh": {"mesh_preset", "n_cores", "process_mode"},
    "solver": {"end_time", "write_interval"},
}
_KEYS = {"schema", "project_id", "revision", "input", "saved_stages", "runs"}


class ProjectDocuments:
    def __init__(self, workspace):
        self.workspace = workspace
        self.lock = threading.RLock()
        self.path = workspace.path / "project.json"
        self._plain_path()
        if self.path.exists():
            self.value = json.loads(self.path.read_text())
            self._validate(self.value, local=False)
        else:
            self.value = {
                "schema": "shipcfd.project/1",
                "project_id": uuid.uuid4().hex,
                "revision": workspace.current,
                "input": self._latest_input(),
                "saved_stages": {},
                "runs": [],
                # the scope statement; a file saved earlier keeps its own text
                "scope": SCOPE,
            }
            self._write()

    def _latest_input(self):
        if self.workspace.current is None:
            return None
        data = json.loads(
            _owned(
                self.workspace.path, f"revisions/{self.workspace.current}/entered.json"
            ).read_text()
        )["input"]
        # A continuation's saved time belongs to that solver version, not to the case's settings.
        data.pop("start_time", None)
        return data

    def _validate(self, value, *, local=True):
        if (
            not isinstance(value, dict)
            or not _KEYS <= set(value)
            or set(value) - _KEYS - {"scope", "draft"}
            or value["schema"] != "shipcfd.project/1"
            or not isinstance(value.get("scope", ""), str)
            or len(value.get("scope", "")) > 4000
        ):
            raise InputError("Unsupported Hull Resistance CFD project file")
        _identifier(value["project_id"])
        if local and value["project_id"] != self.value["project_id"]:
            raise Conflict(
                "This file belongs to another data folder. Its mesh and run "
                "data must be restored with that workspace; no data was replaced."
            )
        revision = value["revision"]
        if revision is not None and revision not in {
            r["revision"] for r in self.workspace.requests.values()
        }:
            raise InputError("The project refers to a missing preparation revision")
        if value["input"] is not None:
            config_from_input(
                value["input"],
                workspace_path=self.workspace.path,
                allow_legacy_mesh=True,
            )
        if value.get("draft") is not None:
            validate_draft(value["draft"], self.workspace.path)
        if not isinstance(value["saved_stages"], dict) or set(
            value["saved_stages"]
        ) - set(GROUPS) - {"run"}:
            raise InputError("Unsupported project stage")
        for stage, timestamp in value["saved_stages"].items():
            if not isinstance(timestamp, str) or len(timestamp) > 50:
                raise InputError(f"Invalid saved {stage} timestamp")
            datetime.fromisoformat(timestamp)
        if not isinstance(value["runs"], list):
            raise InputError("Invalid project run references")
        known = {r["run_id"]: r for r in self.workspace.runs}
        seen = set()
        for run in value["runs"]:
            if not isinstance(run, dict) or set(run) != {"run_id", "input_sha256"}:
                raise InputError("Invalid project run reference")
            key = _identifier(run["run_id"])
            if (
                key in seen
                or key not in known
                or run["input_sha256"] != known[key]["input_sha256"]
            ):
                raise InputError("Project run data is missing or has changed")
            seen.add(key)
            if key in self.workspace._tombstones:
                continue  # A local deletion receipt retires old project references.
            load_run_record(_owned(self.workspace.path, known[key]["record"]))

    def _write(self):
        self._plain_path()
        _atomic_write(self.path, _json_bytes(self.value))

    def _plain_path(self):
        if self.path.is_symlink():
            raise InputError("The project settings file must not be a symbolic link")
        _owned(self.workspace.path, "project.json")

    def state(self):
        with self.lock:
            value = copy.deepcopy(self.value)
            value["runs"] = [
                r
                for r in value["runs"]
                if r["run_id"] not in self.workspace._tombstones
            ]
            return value

    def save(self, request, *, prepared=False):
        if not isinstance(request, dict) or set(request) != {"stage", "input"}:
            raise InputError("Expected a stage and input")
        stage = request["stage"]
        if not isinstance(stage, str) or stage not in {*GROUPS, "all", "run"}:
            raise InputError("Unsupported save stage")
        config_from_input(request["input"], workspace_path=self.workspace.path)
        with self.lock:
            data = copy.deepcopy(request["input"])
            if stage in GROUPS and self.value["input"] is not None:
                data = copy.deepcopy(self.value["input"])
                for key in GROUPS[stage]:
                    if key in request["input"]:
                        data[key] = request["input"][key]
                    else:
                        data.pop(key, None)
                config_from_input(data, workspace_path=self.workspace.path)
            elif stage == "run" and self.value["input"] is not None:
                data = copy.deepcopy(self.value["input"])
            candidate = copy.deepcopy(self.value)
            candidate["input"] = data
            candidate.pop("draft", None)
            candidate["scope"] = SCOPE  # a new save states the current scope
            if prepared:
                candidate["revision"] = self.workspace.current
            candidate["runs"] = [
                {k: r[k] for k in ("run_id", "input_sha256")}
                for r in self.workspace.retained_runs()
            ]
            for name in (*GROUPS, "run") if stage == "all" else (stage,):
                candidate["saved_stages"][name] = datetime.now(timezone.utc).isoformat()
            self._plain_path()
            _atomic_write(self.path, _json_bytes(candidate))
            self.value = candidate
            return self.state()

    def save_draft(self, draft):
        with self.lock:
            validate_draft(draft, self.workspace.path)
            candidate = copy.deepcopy(self.value)
            candidate["draft"] = copy.deepcopy(draft)
            candidate["scope"] = SCOPE
            for stage in ("setup", "mesh"):
                candidate["saved_stages"][stage] = datetime.now(timezone.utc).isoformat()
            self._plain_path()
            _atomic_write(self.path, _json_bytes(candidate))
            self.value = candidate
            return self.state()

    def client_state(self):
        with self.lock:
            return {**self.state(),
                    "input_draft": input_draft(self.value["input"], self.workspace.path),
                    "prepared_draft": input_draft(self._latest_input(), self.workspace.path)}

    def prepared(self, data):
        self.save({"stage": "all", "input": data}, prepared=True)

    def open(self, value):
        with self.lock:
            self._validate(value)
            self._plain_path()
            _atomic_write(self.path, _json_bytes(value))
            self.value = copy.deepcopy(value)
            return self.state()
