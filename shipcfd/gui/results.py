# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""GUI facade over preserved execution outputs, shared analysis and exports."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import uuid

from shipcfd import methods
from shipcfd.execution_results import (
    ANALYSIS_SCHEMA,
    EXECUTION_SCHEMA,
    analyse_execution,
    capture_execution,
    load_analysis,
    load_execution,
    read_marker,
    reproduction_bundle,
    verify_files,
)
from shipcfd.gui import quick_results
from shipcfd.gui.workspace import Conflict, InputError, _identifier
from shipcfd.run_record import RunRecordError, _owned, _sha, load_run_record


def saved_location(path):
    """Describe an owned local folder; a WSL name alone never becomes a path."""
    path = path.resolve()
    linux_path = path.as_posix()
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    invalid = r'[\\/:*?"<>|\x00-\x1f]'
    explorer = None
    if (
        os.name == "posix"
        and linux_path.startswith("/")
        and distro
        and distro == distro.strip()
        and distro not in {".", ".."}
        and not distro.endswith(".")
        and not re.search(invalid, distro)
        and not re.search(r'[\\:*?"<>|\x00-\x1f]', linux_path)
    ):
        explorer = "\\\\wsl$\\" + distro + linux_path.replace("/", "\\")
    return {"path": str(path), "explorer_path": explorer}


def _read_result(run, root, metadata, *, include_trace=True):
    """Use the same component and identity checks for selection, sweep and export."""
    summary = json.loads((root / "summary.json").read_text())
    summary = quick_results.present(run, summary)
    method = quick_results.check_summary(run, metadata, summary)
    if method == methods.QUICK_ESTIMATE:
        if metadata["analysis_id"] != root.name or not metadata.get("created_utc"):
            raise InputError("Check the saved Quick estimate identity and date.")
        # Check the small execution receipt even in the catalogue. Opening or
        # exporting a result additionally verifies every file via load_analysis.
        case = root.parent.parent
        receipt = _owned(case, f"executions/{summary['execution_id']}/execution.json")
        execution = read_marker(receipt, EXECUTION_SCHEMA)
        if (
            metadata.get("execution_sha256") != _sha(receipt)
            or execution.get("origin", "local") != "local"
            or execution.get("outcome") != "completed"
            or execution.get("execution_id") != summary["execution_id"]
            or execution.get("run_id") != run["run_id"]
            or execution.get("input_sha256") != run["input_sha256"]
        ):
            raise InputError("The Quick estimate does not match a completed local solve.")
        trace = json.loads((root / "trace.json").read_text())
        quick_results.check_trace(summary, trace)
    else:
        trace = json.loads((root / "trace.json").read_text()) if include_trace else None
    return method, summary, trace


class ResultsManager:
    def __init__(self, workspace, queue):
        self.workspace, self.queue = workspace, queue
        self.lock = threading.RLock()
        self.finalized, self.errors = set(), {}

    def record(self, run_id):
        summary = self._run(run_id)
        return load_run_record(_owned(self.workspace.path, summary["record"]))

    def _run(self, run_id):
        _identifier(run_id)
        if run_id in self.workspace._tombstones:
            raise InputError("This case was permanently deleted")
        summary = next((r for r in self.workspace.runs if r["run_id"] == run_id), None)
        if summary is None:
            raise InputError("Run does not belong to a published preparation")
        return summary

    def finalize(self, state):
        segment = (state["job_id"], state["active_attempt"])
        if (
            segment in self.finalized
            or state["phase"] != "solve"
            or state["status"] != "finished"
            or not state["result"]
            or state["result"]["processes_stopped"] is not True
        ):
            return
        with self.lock:
            if state["job_id"] in self.workspace._tombstones:
                return
            try:
                root = capture_execution(self.workspace.path, state)
                if state["outcome"] == "completed":
                    record = self.record(state["job_id"])
                    key = uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        "shipcfd:auto:" + state["job_id"] + ":" + root.name,
                    ).hex
                    analyse_execution(record.path, root.name, request_id=key)
                self.errors.pop(state["job_id"], None)
            except Exception as exc:  # noqa: BLE001 — analysis failure never changes solver status
                self.errors[state["job_id"]] = str(exc)
            finally:
                self.finalized.add(segment)

    def catalogue(self, runs):
        executions, analyses, case_locations = [], [], {}
        with self.lock:
            errors = dict(self.errors)
            for run in runs:
                root = self.workspace.path / run["record"]
                case_locations[run["run_id"]] = saved_location(root.parent)
                for path in (root.parent / "executions").glob("*/execution.json"):
                    if path.parent.name.startswith("."):
                        continue
                    try:
                        data = read_marker(path, EXECUTION_SCHEMA)
                    except (RunRecordError, ValueError, KeyError, TypeError, OSError) as exc:
                        if run.get("method") != methods.QUICK_ESTIMATE:
                            raise
                        errors[run["run_id"]] = str(exc)
                        continue
                    executions.append(
                        {
                            "run_id": run["run_id"],
                            "execution_id": data["execution_id"],
                            "outcome": data["outcome"],
                            "origin": data.get("origin", "local"),
                            "created_utc": data.get("created_utc", ""),
                        }
                    )
                for path in (root.parent / "analyses").glob("*/analysis.json"):
                    if path.parent.name.startswith("."):
                        continue
                    try:
                        raw = json.loads(path.read_text())
                        if not isinstance(raw, dict) or raw.get("schema") != ANALYSIS_SCHEMA:
                            continue
                        data = read_marker(path, ANALYSIS_SCHEMA)
                        names = {"summary.json"}
                        if run.get("method") == methods.QUICK_ESTIMATE:
                            names.add("trace.json")
                        entries = [f for f in data["artifacts"] if f["path"] in names]
                        if {f["path"] for f in entries} != names:
                            raise InputError("The saved result files are incomplete.")
                        verify_files(path.parent, entries)
                        method, summary, _ = _read_result(
                            run, path.parent, data, include_trace=False
                        )
                    except (RunRecordError, ValueError, KeyError, TypeError, OSError) as exc:
                        # Keep rejected totals off the curve without blocking other cases.
                        if run.get("method") != methods.QUICK_ESTIMATE and not isinstance(exc, InputError):
                            raise
                        errors[run["run_id"]] = str(exc)
                        continue
                    analyses.append(
                        {
                            "method": method,
                            "run_id": run["run_id"],
                            "analysis_id": data["analysis_id"],
                            "execution_id": data["execution_id"],
                            "execution_origin": summary.get(
                                "execution_origin", "local"
                            ),
                            "created_utc": data["created_utc"],
                            "Fn": summary["Fn"],
                            "U": summary["U"],
                            "R_T": summary["post"]["R_T"],
                            "C_T": summary["post"]["C_T"],
                            "diagnostic": summary["diagnostic"],
                            "revision": run["record"].split("/")[1],
                            "saved_location": saved_location(path.parent),
                        }
                    )
            return {
                "executions": executions,
                "analyses": analyses,
                "analysis_errors": errors,
                "saved_locations": {
                    "workspace": saved_location(self.workspace.path),
                    "cases": case_locations,
                },
            }

    def analyse(self, request):
        required = {
            "run_id",
            "input_sha256",
            "request_id",
            "t_start",
            "diagnostic",
        }
        if (
            not isinstance(request, dict)
            or not required.issubset(request)
            or set(request) - required - {"execution_id"}
        ):
            raise InputError("Unsupported analysis request")
        record = self.record(request["run_id"])
        if self._run(request["run_id"]).get("method") == methods.QUICK_ESTIMATE:
            raise InputError("Quick estimate uses a fixed iteration interval.")
        if request["input_sha256"] != _sha(record.path):
            raise Conflict("Stale run checksum")
        _identifier(request["request_id"])
        with self.lock:
            self.record(request["run_id"])
            if "execution_id" in request:
                # A selected saved analysis belongs to one sealed execution.
                # Never substitute a newer local segment or a different import.
                try:
                    _, execution, _ = load_execution(
                        record.path,
                        _identifier(request["execution_id"]),
                        check_mtime=True,
                    )
                except FileNotFoundError as exc:
                    raise InputError(
                        "The selected execution is unavailable for this case; refresh Results"
                    ) from exc
            else:
                state = self.queue.get(request["run_id"])
                execution = capture_execution(self.workspace.path, state)
            output = analyse_execution(
                record.path,
                execution.name,
                t_start=request["t_start"],
                request_id=request["request_id"],
                diagnostic=request["diagnostic"],
            )
            self.errors.pop(request["run_id"], None)
            return self.result(request["run_id"], output.name)

    def result(self, run_id, analysis_id):
        record = self.record(run_id)
        root, metadata = load_analysis(record.path, _identifier(analysis_id))
        _, summary, trace = _read_result(self._run(run_id), root, metadata)
        return {
            "summary": summary,
            "trace": trace,
            "created_utc": metadata["created_utc"],
            "saved_locations": {
                "workspace": saved_location(self.workspace.path),
                "case": saved_location(record.path.parent),
                "analysis": saved_location(root),
            },
        }

    def quick_analysis(self, run_id, analysis_id):
        """The folder of a Quick estimate's analysis, its identity, numbers and history checked."""
        record = self.record(run_id)
        root, marker = load_analysis(record.path, _identifier(analysis_id))
        method, _, _ = _read_result(self._run(run_id), root, marker)
        if method != methods.QUICK_ESTIMATE:
            raise InputError("This case is not a Quick estimate.")
        return root

    def _report_names(self, run_id):
        """What the user calls the case, and the hull file it was entered with."""
        metadata = getattr(self.workspace, "_metadata", {}).get(run_id) or {}
        revision = str(self._run(run_id).get("record", "")).split("/")[1:2]
        entered = next((r for r in getattr(self.workspace, "requests", {}).values() if [r.get("revision")] == revision), {})
        return {"case_name": metadata.get("display_name"), "hull_name": entered.get("filename")}

    def download(self, run_id, analysis_id, kind):
        record = self.record(run_id)
        if kind == "bundle":
            # The old bundle directs readers to reanalyse a time window in seconds.
            if self._run(run_id).get("method") == methods.QUICK_ESTIMATE:
                raise InputError("Export the Quick estimate components as CSV.")
            with self.lock:
                self.record(run_id)  # A queued export cannot revive a deleted case.
                if analysis_id is not None:
                    _, analysis = load_analysis(record.path, _identifier(analysis_id))
                    execution_id = analysis["execution_id"]
                else:
                    state = self.queue.get(run_id)
                    execution_id = capture_execution(self.workspace.path, state).name
                return (
                    reproduction_bundle(record.path, execution_id, analysis_id),
                    "application/zip",
                    f"run-{run_id[:12]}.zip",
                )
        names = {
            "csv": ("results.csv", "text/csv"),
            "history": ("history.csv", "text/csv"),
        }
        if kind not in {*names, "report", "report-html"}:
            raise InputError("Unsupported export kind")
        root, marker = load_analysis(record.path, _identifier(analysis_id))
        method, _, _ = _read_result(self._run(run_id), root, marker, include_trace=False)
        prefix = f"{run_id[:12]}-" + ("quick-" if method == methods.QUICK_ESTIMATE else "")
        if kind in ("report", "report-html"):
            # The report is made now from what the analysis holds; the analysis
            # folder, with its report.html, is read and not changed. The PDF is not tagged, so
            # the same report is also given as a web page that a screen reader can follow,
            # written from the same composition.
            from shipcfd.report_pdf import render_html, render_pdf

            arguments = dict(
                **self._report_names(run_id),
                hull_path=record.path.parent / "inputs/generated/constant/triSurface/hull.stl",
            )
            if kind == "report-html":
                return render_html(root, record, **arguments), "text/html; charset=utf-8", prefix + "report.html"
            return render_pdf(root, record, **arguments), "application/pdf", prefix + "report.pdf"
        name, mime = names[kind]
        return (root / name).read_bytes(), mime, prefix + name

    def stop_advice(self, request):
        from shipcfd.gui.stop_advice import force_stop_advice

        if not isinstance(request, dict) or set(request) != {"run_id", "input_sha256", "t_start"}:
            raise InputError("Unsupported stop-advice request")
        run_id = _identifier(request["run_id"])
        state = self.queue.get(run_id)
        if request["input_sha256"] != state["input_sha256"]:
            raise Conflict("Stale case checksum")
        self.record(run_id)  # its checks
        if state["phase"] != "solve" or not state.get("active_attempt"):
            return {"status": "unavailable", "reason": "No solver force history is available"}
        case = _owned(self.workspace.path, state["active_attempt"] + "/case")
        return {"run_id": run_id, **force_stop_advice(case, t_start=request["t_start"])}

    def history(self, run_id):
        state = self.queue.get(_identifier(run_id))
        record = self.record(run_id)
        # The solver of a Quick estimate counts iterations; the page names that axis.
        quick = record.method == methods.QUICK_ESTIMATE
        axis = {"x": "iteration"} if quick else {}
        if state["phase"] != "solve" or state["status"] not in {
            "running",
            "stop_requested",
            "finished",
            "recovery_required",
        } or not state.get("active_attempt"):
            return {"run_id": run_id, "provisional": True, "time_s": [], "Fx_full_N": [], **axis,
                    "residuals": {"time_s": [], "series": [], "label": f"No solver {'iteration' if quick else 'timestep'} is available for this settings version yet."}}
        case = _owned(self.workspace.path, state["active_attempt"] + "/case")
        from shipcfd.gui.monitor import _plain, residual_history

        try:
            residuals = residual_history(case, quick=quick)
        except (OSError, ValueError) as exc:
            residuals = {"time_s": [], "series": [], "label": "Residuals unavailable: " + str(exc)}
        identity = {"run_id": run_id, "attempt": state["active_attempt"], "residuals": residuals, **axis,
                    "solver_status": state["status"], "solver_outcome": state.get("outcome"),
                    "normalization": {"rho": record.manifest.rho_water, "area": record.S_used,
                                      "speed": record.manifest.U_inlet}}
        candidates = []
        base = _plain(case, "postProcessing/forces")
        for index, path in enumerate(base.glob("*/*.dat")):
            if index >= 4096:
                raise InputError("Too many force-history files for a bounded plot snapshot")
            path = _plain(case, path.relative_to(case).as_posix())
            if re.fullmatch(r"force(?:_[-+0-9.eE]+)?\.dat", path.name):
                try:
                    number = float(path.parent.name)
                except ValueError:
                    continue
                if math.isfinite(number) and number >= 0:
                    candidates.append(
                        (number, path.name != "force.dat", path.name, path)
                    )
        if not candidates:
            return {"provisional": True, "time_s": [], "Fx_full_N": [], **identity}
        path = _plain(case, max(candidates)[-1].relative_to(case).as_posix())
        if path.stat().st_nlink != 1:
            raise InputError("Linked force-history output is unsupported")
        with path.open("rb") as stream:
            start = max(0, path.stat().st_size - 256 * 1024)
            stream.seek(start)
            raw = stream.read(256 * 1024)
        lines = raw.splitlines()
        if start:
            lines = lines[1:]
        if raw and not raw.endswith(b"\n"):
            lines = lines[:-1]
        values = []
        for line in lines:
            if line.lstrip().startswith(b"#"):
                continue
            try:
                row = [
                    float(v)
                    for v in line.replace(b"(", b" ").replace(b")", b" ").split()[:10]
                ]
            except ValueError:
                continue
            if len(row) == 10 and row[0] >= 0 and all(math.isfinite(v) for v in row):
                if values and row[0] < values[-1][0]:
                    continue
                sample = (row[0], 2 * row[1], 2 * row[4], 2 * row[7])
                if values and row[0] == values[-1][0]:
                    values[-1] = sample
                else:
                    values.append(sample)
        values = values[-800:]
        return {
            **identity,
            "provisional": True,
            "time_s": [p[0] for p in values],
            "Fx_full_N": [p[1] for p in values],
            "Fx_pressure_full_N": [p[2] for p in values],
            "Fx_viscous_full_N": [p[3] for p in values],
            "source": path.relative_to(case).as_posix(),
            "label": ("Viscous force on the full hull along x, with its pressure and shear parts, from the recent iterations. "
                      "The empirical wave, bulb and transom terms are added in Results." if quick else
                      "Force on the full hull along x, from the recent complete samples. Results uses the whole saved history."),
        }
