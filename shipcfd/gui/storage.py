# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Small stage saves and explicitly requested browsing of owned workspace folders.

Friendly browsing aliases are never execution inputs. Windows folder opening is
an authenticated, one-shot stdout/claim/receipt protocol with the launcher;
normal WSL interoperability and host writes remain disabled.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from shipcfd import methods
from shipcfd.execution_results import load_analysis
from shipcfd.gui.results import saved_location
from shipcfd.gui.workspace import Conflict, InputError, _identifier
from shipcfd.local_jobs import JobError
from shipcfd.meshing import TA_NUMERICS
from shipcfd.run_record import _atomic_write, _json_bytes, _sha, load_run_record
from shipcfd.scope import SCOPE

FOLDER_EVENT = "OPENNAOE_OPEN_FOLDER="
MARKER = ".hullcfd-folder.json"


def _plain(root, path, *, directory=False):
    """Reject links at every component without resolving an untrusted target."""
    path = Path(os.path.abspath(path))
    root = Path(root)
    if not path.is_relative_to(root):
        raise Conflict("Saved folder is outside this workspace")
    for item in (root, *reversed(path.parents), path):
        if not item.is_relative_to(root):
            continue
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise Conflict("Linked saved folders are not opened or replaced")
        if item != path and not stat.S_ISDIR(info.st_mode):
            raise Conflict("Saved-folder parent is not a plain directory")
        if item == path and directory and not stat.S_ISDIR(info.st_mode):
            raise Conflict("Saved location is not a plain directory")
    return path


def _read_json(path):
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_nlink != 1
        or path.stat().st_size > 256 * 1024
    ):
        raise Conflict("Saved browsing-folder ownership is unavailable")
    try:
        return json.loads(path.read_text())
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise Conflict("Saved browsing-folder ownership is unreadable") from exc


class FolderRequests:
    """Bounded per-service requests; no browser-supplied path is accepted."""

    def __init__(self, root, *, emit=None, clock=time.monotonic):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.pending = {}
        self.clock = clock
        self.emit = emit or (lambda line: print(line, flush=True))

    def _public(self, value):
        return {
            key: value[key]
            for key in ("request_id", "status", "path", "explorer_path", "message")
        }

    def request(self, path):
        path = _plain(self.root, path, directory=True)
        if not path.is_dir():
            raise InputError("This saved folder is not available yet")
        relative = path.relative_to(self.root).as_posix()
        if relative == ".":
            relative = ""
        descriptor = saved_location(path)
        key = uuid.uuid4().hex
        value = {
            **descriptor,
            "request_id": key,
            "relative_path": relative,
            "status": "unavailable",
            "expires": self.clock() + 60,
            "message": "Saved folder is available. Copy its path if automatic opening is unavailable.",
        }
        event = FOLDER_EVENT + json.dumps(
            {"request_id": key, "relative_path": relative}, separators=(",", ":")
        )
        with self.lock:
            now = self.clock()
            self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
            if (
                sum(
                    v["status"] in {"pending", "claimed"} for v in self.pending.values()
                )
                >= 16
            ):
                raise Conflict(
                    "Several folder requests are still finishing; wait a moment before opening another"
                )
            while len(self.pending) >= 64:
                terminal = next(
                    (
                        k
                        for k, v in self.pending.items()
                        if v["status"] not in {"pending", "claimed"}
                    ),
                    None,
                )
                if terminal is None:
                    break
                del self.pending[terminal]
            if (
                os.environ.get("SHIPCFD_FOLDER_BRIDGE") == "stdout-v1"
                and len(relative) <= 3072
                and len(event) <= 8192
            ):
                value.update(
                    status="pending",
                    message="Opening the saved folder in File Explorer…",
                )
            self.pending[key] = value
            if value["status"] == "pending":
                try:
                    self.emit(event)
                except (OSError, ValueError):
                    value.update(
                        status="failed",
                        message="Files are saved, but the folder could not be opened. Copy its path instead.",
                    )
            return self._public(value)

    def _get(self, key):
        _identifier(key)
        value = self.pending.get(key)
        if value is None:
            raise InputError(
                "Folder request does not belong to this application session"
            )
        if self.clock() >= value["expires"] and value["status"] in {
            "pending",
            "claimed",
        }:
            value.update(
                status="failed",
                message="Files are saved. File Explorer did not acknowledge this request; copy the folder path instead.",
            )
        return value

    def status(self, key):
        with self.lock:
            return self._public(self._get(key))

    def claim(self, request):
        if not isinstance(request, dict) or set(request) != {
            "request_id",
            "relative_path",
        }:
            raise InputError(
                "Folder claim expects its request ID and recorded relative path"
            )
        with self.lock:
            value = self._get(request["request_id"])
            if (
                value["status"] != "pending"
                or request["relative_path"] != value["relative_path"]
            ):
                raise Conflict(
                    "Folder request is no longer pending or its recorded location differs"
                )
            _plain(self.root, Path(value["path"]), directory=True)
            if not Path(value["path"]).is_dir():
                raise Conflict("The requested saved folder is no longer available")
            value["status"] = "claimed"
            return {"request_id": value["request_id"], "allowed": True}

    def receipt(self, request):
        if (
            not isinstance(request, dict)
            or set(request) != {"request_id", "status"}
            or not isinstance(request["status"], str)
            or request["status"] not in {"requested", "failed"}
        ):
            raise InputError(
                "Folder receipt expects its request ID and requested/failed status"
            )
        with self.lock:
            value = self._get(request["request_id"])
            if value["status"] != "claimed":
                raise Conflict(
                    "Folder request was not claimed or has already completed"
                )
            value.update(
                status=request["status"],
                message=(
                    "File Explorer was asked to open the saved folder."
                    if request["status"] == "requested"
                    else "Files are saved, but File Explorer could not be opened. Copy the folder path instead."
                ),
            )
            return {"request_id": value["request_id"], "status": value["status"]}


class WorkspaceStorage:
    def __init__(self, execution):
        self.execution = execution
        self.workspace = execution.workspace
        self.root = self.workspace.path
        self.lock = threading.RLock()
        self.folders = FolderRequests(self.root)

    def _run(self, run_id, expected_sha=None):
        _identifier(run_id)
        state = self.workspace.state()
        run = next(
            (
                r
                for r in state.get("retained_runs", state["runs"])
                if r["run_id"] == run_id
            ),
            None,
        )
        if run is None:
            raise InputError("Case does not belong to this workspace")
        if expected_sha is not None and expected_sha != run["input_sha256"]:
            raise Conflict("Saved case selection changed; refresh the case list")
        record = load_run_record(self.root / run["record"])
        if _sha(record.path) != run["input_sha256"]:
            raise Conflict("Saved case input record changed")
        if "case_id" not in run:
            run = self.workspace._case_summary(run)
        return run, record

    def _owned_directory(self, path, owner):
        path = _plain(self.root, path, directory=True)
        marker = path / MARKER
        if path.exists():
            data = _read_json(marker)
            if (
                not isinstance(data, dict)
                or data.get("owner") != owner
                or set(data) != {"owner", "files", "links"}
                or not isinstance(data["files"], dict)
                or not isinstance(data["links"], dict)
            ):
                raise Conflict(
                    "An existing browsing folder has uncertain ownership and was retained"
                )
        else:
            path.mkdir(mode=0o700)
            data = {"owner": owner, "files": {}, "links": {}}
            _atomic_write(marker, _json_bytes(data))
        return path, data

    def _save_file(self, directory, data, name, content):
        path = _plain(self.root, directory / name)
        if path.exists():
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or data["files"].get(name) != _sha(path)
            ):
                raise Conflict(
                    "An existing saved browsing file was changed; it was retained"
                )
        _atomic_write(path, content)
        data["files"][name] = hashlib.sha256(content).hexdigest()
        _atomic_write(directory / MARKER, _json_bytes(data))

    def _alias(self, directory, data, name, target):
        target = _plain(self.root, target, directory=True)
        if not target.is_dir():
            return
        path = directory / name
        relative = os.path.relpath(target, directory)
        if path.is_symlink():
            recorded = data["links"].get(name)
            if recorded is None or os.readlink(path) != recorded:
                raise Conflict("An existing browsing alias changed; it was retained")
            # Never follow an alias to establish authority. Verify the exact
            # previously recorded target stays within our canonical namespace.
            _plain(self.root, directory / recorded, directory=True)
            if recorded == relative:
                return
        elif path.exists():
            raise Conflict("An existing browsing item was retained instead of replaced")
        temporary = directory / (".link-" + uuid.uuid4().hex)
        try:
            temporary.symlink_to(relative, target_is_directory=True)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        data["links"][name] = relative
        _atomic_write(directory / MARKER, _json_bytes(data))

    def _browse(self, run, record):
        name = run["display_name"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.+-]{0,100}", name):
            raise Conflict("The saved case has no portable browsing-folder name")
        project_id = self.execution.projects.state()["project_id"]
        cases, _ = self._owned_directory(
            self.root / "cases",
            {"schema": "shipcfd.case-folders/1", "project_id": project_id},
        )
        logical, _ = self._owned_directory(
            cases / name,
            {
                "schema": "shipcfd.logical-case-folder/1",
                "project_id": project_id,
                "case_id": run["case_id"],
            },
        )
        directory, data = self._owned_directory(
            logical / f"settings-v{run['case_version']}",
            {
                "schema": "shipcfd.case-version-folder/1",
                "project_id": project_id,
                "run_id": run["run_id"],
                "input_sha256": run["input_sha256"],
            },
        )
        self._alias(directory, data, "Inputs", record.path.parent / "inputs")
        try:
            job = self.execution.queue.get(run["run_id"])
        except JobError:
            job = None
        quick = run.get("method") == methods.QUICK_ESTIMATE
        result_files = (
            "Results-<id>: exported results.csv, history.csv by iteration, report.pdf and "
            "report.html (the same report as a web page, which a screen reader can "
            "follow) when Save results was used. In the CSV files resistance is in N "
            "and coefficients are unscaled.\n"
            if quick else
            "Results-<id>: exported results.csv, history.csv, report.pdf and "
            "report.html (the same report as a web page, which a screen reader "
            "can follow) when Save results was used.\n"
        )
        quick_fields = (
            "Quick estimate uses solver iterations. Numbered output folders refer "
            "to iterations. The double body has no air-water interface. The empirical "
            "wave, bulb and transom terms enter the final estimate only.\n"
            "Keep the entire workspace to reopen the case. Leave the original "
            "solver outputs and browsing metadata unchanged.\n"
        )
        guide = [
            f"Case files for {name}, settings v{run['case_version']}\n",
            ("This named folder is a browsing index, not the live OpenFOAM case.\n"
            "Inputs, Mesh, Mesh-<id>, Solve, Solve-<id> and Analyses are Linux "
            "directory links. Windows Explorer may display them as small files. "
            "They do not contain or compress the flow fields.\n"),
            ("case.hullcfd: a copy of the project's settings and references, "
            "written by a Save action; not a self-contained mesh/results backup.\n"
            "case.json: saved case identity and solver settings.\n"
            "mesh-status.json, solver-status.json, run-status.json and "
            "results-status.json: snapshots written by the corresponding Save "
            "action; not the current live solver status or flow fields.\n"
            ".hullcfd-folder.json: ownership/index metadata used by Hull Resistance CFD.\n"
            + result_files),
            ("In Build mesh, Solve or Results, select this case and choose "
            "Project file location: it opens the project folder and this case's "
            "actual mesh and solver folders. Open solver files in Solve opens "
            "the actual latest solver attempt even during a run. "
            "If Explorer cannot open a folder, copy the path shown by the app.\n"),
        ]
        if job and job.get("phase") == "solve" and job.get("active_attempt"):
            solve = _plain(self.root, self.root / job["active_attempt"] / "case", directory=True)
            if solve.is_dir():
                location = saved_location(solve)
                guide.append(f"Actual solver folder (Linux): {location['path']}\n")
                if location["explorer_path"]:
                    guide.append(f"Actual solver folder (Windows): {location['explorer_path']}\n")
        guide.append(
            quick_fields if quick else
            "\nNumbered folders such as 0.05, 0.1 and 0.15 contain saved flow "
            "fields, not one file per time. Serial runs write them in the solver "
            "case; parallel runs write them under processor0, processor1, etc. "
            "The 0 folder is initialization, not a computed result.\n"
            "U is velocity; p/p_rgh are pressure fields; alpha.water is water "
            "fraction; k/omega/nut are turbulence fields. Available fields vary "
            "with the output. Field files commonly have no extension and are binary.\n"
            f"Save fields every controls physical-time output, not numerical "
            f"time steps. The fixed-hull settings retain the latest "
            f"{TA_NUMERICS.purge_write} scheduled full-field "
            "writes per solver segment; older scheduled field folders are removed. "
            "It does not remove the force/residual histories in postProcessing.\n"
            "postProcessing/forces contains force history; solverInfo contains "
            "residual history; yPlus contains wall-unit summaries; freeSurface "
            "contains written hull/interface surfaces when available.\n"
            "Keep the entire workspace for reopening/backup. Earlier solve and "
            "continuation attempts remain separate. A currently written time may "
            "be incomplete. Do not edit live files or browsing metadata.\n"
        )
        self._save_file(directory, data, "Case-files.txt", "\n".join(guide).encode("utf-8"))
        if job and job.get("accepted_mesh"):
            mesh = self.root / job["accepted_mesh"]["case"]
            self._alias(directory, data, "Mesh-" + mesh.parent.name[:8], mesh)
            self._alias(directory, data, "Mesh", mesh)
        if (
            job
            and job["phase"] == "solve"
            and job["status"] == "finished"
            and (job.get("result") or {}).get("processes_stopped") is True
        ):
            solve = self.root / job["active_attempt"] / "case"
            self._alias(directory, data, "Solve-" + solve.parent.name[:8], solve)
            self._alias(directory, data, "Solve", solve)
            location = saved_location(solve)
            guide = (
                f"Saved solver files for {name}, settings v{run['case_version']}\n\n"
                "The Inputs, Mesh and Solve items are Linux browsing links. "
                "Windows Explorer may display them as small files.\n"
                "Use Solve > Open solver files in Hull Resistance CFD, or copy the actual path below.\n\n"
                f"Linux folder: {location['path']}\n"
                + (f"Windows Explorer folder: {location['explorer_path']}\n" if location['explorer_path'] else "")
                + (quick_fields if quick else
                "\nNumbered folders such as 0.05 and 0.1 hold saved flow fields. "
                "For parallel runs, look inside processor0, processor1, etc.\n"
                "U, p_rgh and alpha.water are OpenFOAM fields without file extensions. "
                "Resistance reports are created separately by analysis.\n"
                "Keep these files unchanged. Use Continue saved solution to verify a restart.\n")
            )
            self._save_file(directory, data, "Solver-files.txt", guide.encode("utf-8"))
        self._alias(directory, data, "Analyses", record.path.parent / "analyses")
        self._save_file(
            directory,
            data,
            "case.json",
            _json_bytes(
                {
                    "case_name": name,
                    "settings_version": run["case_version"],
                    "run_id": run["run_id"],
                    "input_sha256": run["input_sha256"],
                    "record": run["record"],
                    "solver_settings": run["solver_settings"],
                }
            ),
        )
        return directory, data

    def sync(self, runs=None):
        """Browsing presentation never blocks successful case publication."""
        warnings = []
        with self.lock:
            for summary in runs or self.workspace.state()["runs"]:
                try:
                    run, record = self._run(summary["run_id"])
                    self._browse(run, record)
                except (OSError, ValueError, JobError) as exc:
                    warnings.append(str(exc))
        return warnings

    def _selected_folder(self, run, record):
        try:
            directory, data = self._browse(run, record)
            return directory, data, None
        except (OSError, ValueError, JobError):
            return (
                record.path.parent,
                None,
                "The named browsing folder could not be updated; the original saved case folder is available. Existing browsing files were retained.",
            )

    def open(self, request):
        if not isinstance(request, dict) or not isinstance(request.get("kind"), str):
            raise InputError("Choose a saved project or case folder")
        kind = request["kind"]
        if kind == "workspace":
            if set(request) != {"kind"}:
                raise InputError("Project folder opening accepts no supplied paths")
            return self.folders.request(self.root)
        if (
            kind not in {"case", "mesh", "mesh_files", "solve", "results"}
            or not {"run_id", "input_sha256"}.issubset(request)
            or set(request) - {"kind", "run_id", "input_sha256", "analysis_id"}
            or ("analysis_id" in request and kind != "results")
        ):
            raise InputError("Unsupported saved-folder selection")
        with self.lock:
            run, record = self._run(request["run_id"], request["input_sha256"])
            analysis = None
            if "analysis_id" in request:
                analysis, _ = load_analysis(
                    record.path, _identifier(request["analysis_id"])
                )
            if kind == "mesh_files":
                # The accepted mesh itself, not the named browsing folder, whose
                # Mesh item is a Linux link that Windows Explorer cannot open.
                try:
                    job = self.execution.queue.get(run["run_id"])
                except JobError as exc:
                    raise InputError("This case has no accepted mesh yet") from exc
                if job["input_sha256"] != run["input_sha256"]:
                    raise Conflict("Mesh folder belongs to a different saved case")
                if not job.get("accepted_mesh"):
                    raise InputError("This case has no accepted mesh yet")
                path = _plain(
                    self.root, self.root / job["accepted_mesh"]["case"], directory=True
                )
                warning = (
                    "This is the actual folder of the accepted mesh. The mesh is in "
                    "constant/polyMesh, under processor0, processor1, etc. for a "
                    "parallel mesh. Do not edit these files."
                )
            elif kind == "solve":
                try:
                    job = self.execution.queue.get(run["run_id"])
                except JobError as exc:
                    raise InputError("This case has no solver files yet") from exc
                if job["input_sha256"] != run["input_sha256"]:
                    raise Conflict("Solver folder belongs to a different saved case")
                if job["phase"] != "solve" or not job.get("active_attempt"):
                    raise InputError("This case has no solver files yet")
                path = _plain(
                    self.root, self.root / job["active_attempt"] / "case", directory=True
                )
                warning = (
                    "This is the Quick estimate solver folder. Numbered folders refer to "
                    "iterations. Look under processor0, processor1 and so on for a parallel "
                    "run. The double body has velocity U and pressure p fields. A save in "
                    "progress may be incomplete. Do not edit these files."
                    if run.get("method") == methods.QUICK_ESTIMATE else
                    "This is the actual solver folder. Saved flow states are in "
                    "numbered time folders, under processor0, processor1, etc. for "
                    "parallel runs. They contain OpenFOAM fields such as U, p_rgh "
                    "and alpha.water; they are not PDF or CSV reports. The current "
                    "write may be incomplete while solving. Do not edit these files."
                )
            else:
                path, _, warning = self._selected_folder(run, record)
            if analysis is not None:
                path = analysis
            result = self.folders.request(path)
            if warning:
                result["message"] = warning + " " + result["message"]
            return result

    def _project_copy(self, value, path):
        path = _plain(self.root, path)
        if path.exists():
            current = _read_json(path)
            self.execution.projects._validate(current)
        _atomic_write(path, _json_bytes(value))
        return path

    def _open_after_save(self, path):
        try:
            return self.folders.request(path)
        except (OSError, ValueError) as exc:
            return {
                **saved_location(path),
                "request_id": uuid.uuid4().hex,
                "status": "failed",
                "message": "Files are saved, but the folder could not be opened. "
                + str(exc),
            }

    def save(self, request):
        if not isinstance(request, dict) or not isinstance(request.get("stage"), str):
            raise InputError("Choose the stage to save")
        stage = request["stage"]
        if stage == "draft":
            if set(request) != {"stage", "input"}:
                raise InputError("A draft save expects the current input fields only")
            with self.lock:
                value = self.execution.projects.save_draft(request["input"])
                path = self.root / "OpenNAOE-HullCFD.hullcfd"
                warning = None
                try:
                    self._project_copy(value, path)
                except (OSError, ValueError):
                    path = self.execution.projects.path
                    warning = "Draft saved in this workspace; the project export could not be updated."
                return {"saved": True, "stage": stage, "saved_file": str(path),
                        **({"warning": warning} if warning else {})}
        global_stages = {"project": "all", "setup": "setup", "mesh_settings": "mesh"}
        if stage in global_stages:
            if set(request) != {"stage", "input"}:
                raise InputError("This settings save expects the current input only")
            with self.lock:
                value = self.execution.projects.save(
                    {"stage": global_stages[stage], "input": request["input"]}
                )
                warning = None
                path = self.root / "OpenNAOE-HullCFD.hullcfd"
                try:
                    self._project_copy(value, path)
                except (OSError, ValueError):
                    path = self.execution.projects.path
                    warning = "Settings are saved; the existing project export was retained because it could not be safely replaced."
                folder = self._open_after_save(self.root)
                return {
                    "saved": True,
                    "stage": stage,
                    "saved_file": str(path),
                    "folder": folder,
                    **({"warning": warning} if warning else {}),
                }
        fields = {"stage", "run_id", "input_sha256"} | (
            {"analysis_id"} if stage == "results" else set()
        )
        if stage == "mesh" and "open_folder" in request:
            fields.add("open_folder")
            if type(request["open_folder"]) is not bool:
                raise InputError("open_folder must be true or false")
        quiet_mesh = stage == "mesh" and request.get("open_folder") is False
        if stage not in {"mesh", "solver", "run", "results"} or set(request) != fields:
            raise InputError(
                "This stage save expects its selected case and saved analysis, without paths"
            )
        with self.lock:
            run, record = self._run(request["run_id"], request["input_sha256"])
            try:
                job = self.execution.queue.get(run["run_id"])
            except JobError:
                job = None
            if stage == "mesh" and not (job and job.get("accepted_mesh")):
                raise InputError(
                    "Build and accept this case's mesh before saving its mesh record"
                )
            if stage == "mesh":
                try:
                    self.execution.queue._verify_mesh(job)
                except (JobError, OSError) as error:
                    raise InputError(
                        "The saved mesh is missing files or has changed. "
                        "Build the mesh again before continuing to Solve. "
                        "Existing files have been kept."
                    ) from error
            source = None
            if stage == "results":
                analysis_id = _identifier(request["analysis_id"])
                if run.get("method") == methods.QUICK_ESTIMATE:
                    # Reject an inconsistent estimate before writing any browsing copies.
                    source = self.execution.results.quick_analysis(
                        run["run_id"], analysis_id
                    )
                else:
                    source, _ = load_analysis(record.path, analysis_id)
            directory, data, warning = self._selected_folder(run, record)
            if quiet_mesh and data is None:
                raise InputError(
                    "The mesh is stored, but its named case record could not be saved safely. "
                    "Check the case folder and retry. Existing files have been kept."
                )
            # Canonical outputs are already durably saved by their workers.
            # This action records the selected version; it never copies a mesh,
            # rewrites a frozen solver control or launches work.
            value = self.execution.projects.state()
            # This file reopens the selected case, not an unrelated form draft.
            value.pop("draft", None)
            entered_path = _plain(
                self.root,
                self.root / "revisions" / run["record"].split("/")[1] / "entered.json",
            )
            if (
                not entered_path.is_file()
                or entered_path.stat().st_nlink != 1
                or entered_path.stat().st_size > 96 * 1024 * 1024
            ):
                raise Conflict(
                    "The selected case's entered settings are unavailable or too large to copy safely"
                )
            entered = json.loads(entered_path.read_text())["input"]
            if entered.get("method", methods.DEFAULT) != run.get("method", methods.DEFAULT):
                raise Conflict("The saved settings and selected case use different methods.")
            # A continuation's saved time belongs to that solver version; a case opened from this
            # file starts its solve from 0 s.
            entered.pop("start_time", None)
            value.update(
                input=copy.deepcopy(entered),
                revision=run["record"].split("/")[1],
                runs=[{k: run[k] for k in ("run_id", "input_sha256")}],
                scope=SCOPE,  # a new case.hullcfd states the current scope
            )
            value["saved_stages"]["run" if stage == "results" else stage] = (
                datetime.now(timezone.utc).isoformat()
            )
            self.execution.projects._validate(value)
            saved_file = None
            try:
                if data is not None:
                    self._save_file(directory, data, "case.hullcfd", _json_bytes(value))
                    saved_file = directory / "case.hullcfd"
                    self._save_file(
                        directory,
                        data,
                        f"{stage}-status.json",
                        _json_bytes(
                            {
                                "stage": stage,
                                "saved_utc": datetime.now(timezone.utc).isoformat(),
                                "run_id": run["run_id"],
                                "input_sha256": run["input_sha256"],
                                "solver_settings": run["solver_settings"],
                                "execution": (
                                    {
                                        key: job.get(key)
                                        for key in (
                                            "phase",
                                            "status",
                                            "outcome",
                                            "active_attempt",
                                        )
                                    }
                                    if job
                                    else {"status": "not_started"}
                                ),
                            }
                        ),
                    )
                if stage == "results":
                    if data is not None:
                        export, exported = self._owned_directory(
                            directory / ("Results-" + analysis_id[:12]),
                            {
                                "schema": "shipcfd.saved-results-folder/1",
                                "run_id": run["run_id"],
                                "analysis_id": analysis_id,
                            },
                        )
                        exports = (
                            ("csv", "results.csv"),
                            ("history", "history.csv"),
                            ("report", "report.pdf"),
                            # The same report as a web page, for a screen reader.
                            ("report-html", "report.html"),
                        )
                        for kind, name in exports:
                            content, _, _ = self.execution.results.download(
                                run["run_id"], analysis_id, kind
                            )
                            self._save_file(export, exported, name, content)
                        directory = export
                    else:
                        directory = source
            except (OSError, ValueError) as error:
                if quiet_mesh:
                    raise InputError(
                        "The mesh is stored, but its case record could not be saved. "
                        "Check free disk space and folder access, then retry. "
                        "Existing mesh files have been kept."
                    ) from error
                directory = source if source is not None else record.path.parent
                saved_file = record.path
                warning = "The original stage data remains saved. Its named browsing copy could not be updated safely; the original folder is available and existing browsing files were retained."
            folder = None if quiet_mesh else self._open_after_save(directory)
            return {
                "saved": True,
                "stage": stage,
                "run_id": run["run_id"],
                "input_sha256": run["input_sha256"],
                **({"mesh_verified": True} if stage == "mesh" else {}),
                "case_name": run["display_name"],
                "saved_file": str(saved_file) if saved_file else str(record.path),
                "folder": folder,
                **({"warning": warning} if warning else {}),
            }
