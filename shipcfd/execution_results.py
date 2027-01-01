# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Preserve terminal solver outputs and create traceable analysis revisions.

No solver is launched here. Only a controller's confirmed terminal solve can
be captured. Analyses read the preserved copy, never the live working case.
"""

from __future__ import annotations

from shipcfd import command_name

import csv
import dataclasses
import hashlib
import io
import json
import math
import os
import shutil
import stat
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from shipcfd import NATIVE_BUILD

import numpy as np

from shipcfd.post import load_histories, post_from_record
from shipcfd.run_record import (
    RunRecordError,
    _atomic_write,
    _json_bytes,
    _owned,
    _sha,
    load_run_record,
    software_identity,
)
from shipcfd.scope import FULL_NAME, NAME, SCOPE, run_scope, run_scope_lines
from shipcfd.transfer_storage import private_binary_file, private_directory_tree

EXECUTION_SCHEMA = "shipcfd.execution-output/1"
ANALYSIS_SCHEMA = "shipcfd.execution-analysis/1"


def finite_json(value):
    """Strict JSON; an unavailable physical quantity remains null."""
    if dataclasses.is_dataclass(value):
        return finite_json(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {k: finite_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [finite_json(v) for v in value]
    if isinstance(value, np.generic):
        return finite_json(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def identifier(value):
    if not isinstance(value, str) or uuid.UUID(value).hex != value:
        raise RunRecordError("invalid output/analysis identity")
    return value


def inventory(root, paths):
    result = []
    for path in sorted(set(paths)):
        relative = path.relative_to(root)
        if any(
            (root / Path(*relative.parts[:i])).is_symlink()
            for i in range(1, len(relative.parts) + 1)
        ):
            raise RunRecordError("linked output paths are not supported")
        checked = _owned(root, relative.as_posix())
        details = checked.stat()
        if not stat.S_ISREG(details.st_mode):
            raise RunRecordError("outputs must be regular files")
        result.append(
            {
                "path": relative.as_posix(),
                "sha256": _sha(checked),
                "size": details.st_size,
                "mtime_ns": details.st_mtime_ns,
            }
        )
    return result


def verify_files(root, records, *, check_mtime=False):
    seen = set()
    for item in records:
        if set(item) != {"path", "sha256", "size", "mtime_ns"} or item["path"] in seen:
            raise RunRecordError("invalid preserved file inventory")
        seen.add(item["path"])
        file = _owned(root, item["path"])
        actual = inventory(root, [file])[0]
        if any(actual[key] != item[key] for key in ("path", "sha256", "size")):
            raise RunRecordError(
                "preserved output or artifact changed: " + item["path"]
            )
        if check_mtime and actual["mtime_ns"] != item["mtime_ns"]:
            raise RunRecordError(
                "output timestamps changed; restore them from the verified bundle manifest before reanalysis"
            )


def marker(path, data):
    encoded = _json_bytes(data)
    _atomic_write(
        path.with_suffix(path.suffix + ".sha256"),
        hashlib.sha256(encoded).hexdigest().encode(),
    )
    _atomic_write(path, encoded)


def read_marker(path, schema):
    raw = path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != path.with_suffix(path.suffix + ".sha256").read_text()
    ):
        raise RunRecordError("output/analysis record checksum mismatch")
    data = json.loads(raw)
    if data["schema"] != schema:
        raise RunRecordError("unsupported output/analysis schema")
    return data


def _copy(source, target):
    private_directory_tree(target.parent)
    details = source.stat()
    with source.open("rb") as incoming, private_binary_file(target) as outgoing:
        shutil.copyfileobj(incoming, outgoing)
        outgoing.flush()
        os.fchmod(outgoing.fileno(), 0o600 | (details.st_mode & 0o100))
        os.utime(outgoing.fileno(), ns=(details.st_atime_ns, details.st_mtime_ns))
        os.fsync(outgoing.fileno())


def _output_files(case):
    return (
        [
            p
            for p in (case / "postProcessing").rglob("*")
            if p.is_file() or p.is_symlink()
        ]
        + list(case.glob("log.*"))
        + [
            p
            for p in (case / "previous-segments").rglob("log.*")
            if p.is_file() or p.is_symlink()
        ]
    )


def capture_execution(project, state):
    """Called by the owning service after a terminal solve has stopped."""
    project = Path(project).resolve()
    if (
        state["phase"] != "solve"
        or state["status"] != "finished"
        or state["outcome"] not in {"completed", "failed", "cancelled", "interrupted"}
        or not state["result"]
        or state["result"]["processes_stopped"] is not True
    ):
        raise RunRecordError("only a confirmed terminal solve has preservable outputs")
    record = load_run_record(_owned(project, state["record"]))
    if _sha(record.path) != state["input_sha256"]:
        raise RunRecordError("terminal job inputs changed")
    attempt = _owned(project, state["active_attempt"])
    if (
        not attempt.is_relative_to(record.path.parent / "solve")
        or attempt.parent != record.path.parent / "solve"
    ):
        raise RunRecordError("terminal solve attempt does not belong to this run")
    execution_id = identifier(attempt.name)
    destination = record.path.parent / "executions" / execution_id
    if destination.exists():
        load_execution(record.path, execution_id)
        return destination
    result_path = attempt / "result.json"
    if json.loads(result_path.read_text()) != state["result"]:
        raise RunRecordError("controller and termination evidence disagree")
    if state["outcome"] == "completed" and not (
        state["result"]["returncode"] == 0
        and state["result"]["normal_end_reached"] is True
    ):
        raise RunRecordError("completed solve lacks normal completion evidence")
    case = attempt / "case"
    sources = _output_files(case)
    before = inventory(case, sources)
    mesh_case = _owned(project, state["accepted_mesh"]["case"])
    mesh_attempt = mesh_case.parent
    mesh_request = json.loads((mesh_attempt / "request.json").read_text())
    private_directory_tree(destination.parent)
    temporary = Path(tempfile.mkdtemp(prefix=".capturing-", dir=destination.parent))
    try:
        for source in sources:
            _copy(source, temporary / "outputs" / source.relative_to(case))
        proofs = {
            "solve-request.json": attempt / "request.json",
            "solve-result.json": result_path,
            "mesh-request.json": mesh_attempt / "request.json",
        }
        for name in (
            "native-evidence.json",
            "native-owner.json",
            "native-result.json",
            "native-mesh.json",
            "native-mesh-receipt.json",
            "native-fields.json",
            "native-request.json",
        ):
            if (attempt / name).exists():
                proofs[name] = attempt / name
        if (mesh_attempt / "native-evidence.json").exists():
            proofs["mesh-native-evidence.json"] = mesh_attempt / "native-evidence.json"
        proof_before = {name: _sha(source) for name, source in proofs.items()}
        for name, source in proofs.items():
            inventory(project, [source])
            _copy(source, temporary / "proofs" / name)
        _atomic_write(temporary / "proofs/job.json", _json_bytes(state))
        mesh_inputs = mesh_attempt / "inputs"
        mesh_files = [
            p for p in mesh_inputs.rglob("*") if p.is_file() or p.is_symlink()
        ]
        mesh_before = inventory(mesh_inputs, mesh_files)
        expected_mesh = [
            {**f, "path": f["path"].removeprefix("case/")}
            for f in mesh_request["case_files"]
        ]
        if [
            {k: v for k, v in f.items() if k != "mtime_ns"} for f in mesh_before
        ] != expected_mesh:
            raise RunRecordError("accepted mesh input snapshot changed")
        for file in mesh_files:
            _copy(file, temporary / "mesh_inputs" / file.relative_to(mesh_inputs))
        if (
            inventory(case, _output_files(case)) != before
            or inventory(
                mesh_inputs,
                (p for p in mesh_inputs.rglob("*") if p.is_file() or p.is_symlink()),
            )
            != mesh_before
        ):
            raise RunRecordError("solver outputs or mesh inputs changed during capture")
        if any(_sha(source) != proof_before[name] for name, source in proofs.items()):
            raise RunRecordError("execution evidence changed during capture")
        captured = inventory(
            temporary / "outputs",
            (p for p in (temporary / "outputs").rglob("*") if p.is_file()),
        )
        if captured != before:
            raise RunRecordError("captured output bytes/timestamps differ")
        evidence = attempt / "native-evidence.json"
        metadata = {
            "schema": EXECUTION_SCHEMA,
            "execution_id": execution_id,
            "run_id": state["job_id"],
            "input_sha256": state["input_sha256"],
            "outcome": state["outcome"],
            # Display-only availability of the reconstructed mesh and fields,
            # recorded apart from the outcome; full volume fields are not kept.
            "fields_reconstruction": (
                json.loads(evidence.read_text()).get("fields_reconstruction")
                if evidence.is_file()
                else None
            ),
            "termination": state["result"],
            "mesh_yplus_estimate": mesh_request["yplus_estimate"],
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "files": inventory(
                temporary, (p for p in temporary.rglob("*") if p.is_file())
            ),
        }
        load_run_record(record.path)
        for directory in [p for p in temporary.rglob("*") if p.is_dir()] + [temporary]:
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        marker(temporary / "execution.json", metadata)
        os.rename(temporary, destination)
        fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return destination
    except Exception:
        shutil.rmtree(temporary)
        raise


def load_execution(record_path, execution_id, *, check_mtime=False):
    record = load_run_record(record_path)
    root = record.path.parent / "executions" / identifier(execution_id)
    data = read_marker(root / "execution.json", EXECUTION_SCHEMA)
    if (
        data["execution_id"] != execution_id
        or data["run_id"] != record.data["run_id"]
        or data["input_sha256"] != _sha(record.path)
    ):
        raise RunRecordError("execution and frozen preparation do not match")
    verify_files(root, data["files"], check_mtime=check_mtime)
    if any(p.is_symlink() for p in root.rglob("*")):
        raise RunRecordError("linked preserved outputs are not supported")
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if actual != {f["path"] for f in data["files"]} | {
        "execution.json",
        "execution.json.sha256",
    }:
        raise RunRecordError("preserved output set changed")
    origin = data.get("origin", "local")
    if origin == "cluster_import":
        from shipcfd.cluster import verify_import_execution

        verify_import_execution(record, root, data, check_mtime=check_mtime)
        return record, root, data
    if origin != "local":
        raise RunRecordError("unknown execution origin")
    proof = json.loads((root / "proofs/job.json").read_text())
    if (
        proof["job_id"] != data["run_id"]
        or proof["outcome"] != data["outcome"]
        or proof["result"] != data["termination"]
        or proof["result"]["processes_stopped"] is not True
    ):
        raise RunRecordError("preserved terminal evidence is inconsistent")
    return record, root, data


def analyse_execution(
    record_path, execution_id, *, t_start=None, request_id=None, diagnostic=False
):
    from shipcfd.mesh_gate import read_measured_yplus_summary
    from shipcfd.report import render_html
    from shipcfd.validation import write_validation_row

    if t_start is not None and (
        type(t_start) not in (int, float) or not math.isfinite(t_start)
    ):
        raise RunRecordError("averaging start must be finite or default")
    if type(diagnostic) is not bool:
        raise RunRecordError("diagnostic analysis must be explicitly boolean")
    request_id = identifier(request_id or uuid.uuid4().hex)
    record, root, execution = load_execution(
        record_path, execution_id, check_mtime=True
    )
    if execution["outcome"] != "completed" and diagnostic is not True:
        raise RunRecordError(
            "incomplete execution requires explicit diagnostic analysis"
        )
    payload = {
        "execution_id": execution_id,
        "requested_start_s": t_start,
        "diagnostic": diagnostic,
    }
    analyses = record.path.parent / "analyses"
    for path in analyses.glob("*/analysis.json"):
        if path.parent.name.startswith("."):
            continue
        prior = (
            read_marker(path, ANALYSIS_SCHEMA)
            if path.with_suffix(".json.sha256").exists()
            else None
        )
        if prior and prior.get("request_id") == request_id:
            if any(prior[key] != value for key, value in payload.items()):
                raise RunRecordError(
                    "analysis request ID already used with different inputs"
                )
            load_analysis(record.path, prior["analysis_id"])
            return path.parent
    if getattr(record, "method", "time_domain") == "quick_estimate":
        if t_start is not None:
            raise RunRecordError("a Quick estimate averages its last iterations; it takes no start")
        return _analyse_quick(record, root, execution, execution_id, request_id, payload,
                              analyses, diagnostic)
    run = post_from_record(record.path, t_start, output_case_dir=root / "outputs", diagnostic=diagnostic)
    run.post.notes = [
        n for n in run.post.notes if "execution status unverified" not in n
    ]
    run.post.notes += [
        f"Recorded execution {execution_id}: {execution['outcome']}; numerical accuracy not established."
    ]
    if execution.get("origin") == "cluster_import":
        run.post.notes.append(
            "External cluster results: solver completion, generated mesh, initial/continued fields and the configuration actually executed remotely are unverified; frozen input identity and transferred file hashes were checked."
        )
    run.manifest.domain.yplus_estimate = execution["mesh_yplus_estimate"]
    measured_yplus = read_measured_yplus_summary(root / "outputs")
    run.post.notes.append(
        f"Pre-solve estimated hull y+ = {execution['mesh_yplus_estimate']:.3g}."
    )
    if measured_yplus:
        run.post.notes.append(
            f"Measured hull y+ at t={measured_yplus['time']:g} s: mean {measured_yplus['mean']:.3g}, "
            f"range {measured_yplus['minimum']:.3g}–{measured_yplus['maximum']:.3g}; source {measured_yplus['source']}."
        )
    else:
        run.post.notes.append(
            "Measured hull y+ is unavailable in the preserved outputs; the estimate is not a measurement."
        )
    mesh_proof = root / "proofs/mesh-native-evidence.json"
    mesh_gate = (
        json.loads(mesh_proof.read_text()).get("mesh_gate")
        if mesh_proof.is_file()
        else None
    )
    if mesh_gate:
        run.post.notes.append(
            f"Accepted mesh prism-layer coverage: {mesh_gate['coverage_pct']:.3g}%."
        )
    hist = load_histories(root / "outputs")
    analysis_id = uuid.uuid4().hex
    out = analyses / analysis_id
    out.mkdir(parents=True)
    try:
        summary = finite_json(
            {
                "analysis_id": analysis_id,
                "execution_id": execution_id,
                "run_id": record.data["run_id"],
                "Fn": run.fn,
                "U": run.manifest.U_inlet,
                "execution_outcome": execution["outcome"],
                "execution_origin": execution.get("origin", "local"),
                "configuration_provenance": (
                    "executed configuration unverified; diagnostic cluster transfer"
                    if execution.get("origin") == "cluster_import"
                    else "local execution receipts"
                ),
                "diagnostic": diagnostic or execution["outcome"] != "completed",
                "post": dataclasses.asdict(run.post),
                "normalization": {
                    "rho": run.manifest.rho_water,
                    "nu": run.manifest.nu_water,
                    "length": run.manifest.L_pp_used,
                    "length_basis": run.manifest.length_basis,
                    "area": run.S_used,
                    "area_basis": run.S_source,
                    "form_factor": run.form_factor,
                },
                "C_W_reason": "Wave resistance is not independently decomposed.",
                "numerical_uncertainty": "not evaluated",
                "experimental_comparison": None,
                "mesh_yplus_estimate": execution["mesh_yplus_estimate"],
                "actual_yplus": measured_yplus,
                "mesh_gate": mesh_gate,
            }
        )
        _atomic_write(out / "summary.json", _json_bytes(summary))
        exp = run.experimental
        write_validation_row(
            run.manifest,
            run.post,
            exp.C_T_e3 / 1000 if exp else None,
            exp.R_T_N if exp else None,
            run.spec.tolerance_pct,
            out / "results.csv",
            float("nan"),
            run.form_factor,
            run.S_used,
            run.S_source,
            exact_fn=True,
        )
        csv_path = out / "results.csv"
        rows = list(csv.DictReader(io.StringIO(csv_path.read_text())))
        columns = [
            "run_id",
            "execution_id",
            "analysis_id",
            "execution_outcome",
            "execution_origin",
            "diagnostic",
            "configuration_provenance",
            *rows[0],
        ]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, columns)
        writer.writeheader()
        writer.writerow({**rows[0], **{key: summary[key] for key in columns[:7]}})
        _atomic_write(csv_path, stream.getvalue().encode())
        history = io.StringIO(newline="")
        writer = csv.writer(history)
        writer.writerow(
            [
                "time_s",
                "Fx_half_N",
                "Fx_pressure_half_N",
                "Fx_viscous_half_N",
                "C_T",
                "C_P",
                "C_V",
                "execution_origin",
                "diagnostic",
                "configuration_provenance",
            ]
        )
        factor = run.post.coef_per_newton
        for row in hist.forces:
            writer.writerow(
                [
                    row[0],
                    row[1],
                    row[4],
                    row[7],
                    factor * row[1],
                    factor * row[4],
                    factor * row[7],
                    summary["execution_origin"],
                    summary["diagnostic"],
                    summary["configuration_provenance"],
                ]
            )
        _atomic_write(out / "history.csv", history.getvalue().encode())
        _atomic_write(
            out / "report.html",
            render_html(
                run, hist, root / "outputs", t_start,
                execution={**execution, "analysis_diagnostic": summary["diagnostic"]},
                run_record=record.data,
            ).encode(),
        )
        # Display reduction never feeds the post-processor or exported full history.
        indices = display_indices(hist.forces[:, [1, 4, 7]], 1200)
        _atomic_write(
            out / "trace.json",
            _json_bytes(
                finite_json(
                    {
                        "time_s": hist.forces[indices, 0],
                        "C_T": factor * hist.forces[indices, 1],
                        "C_P": factor * hist.forces[indices, 4],
                        "C_V": factor * hist.forces[indices, 7],
                        "raw_sample_count": len(hist.forces),
                        "display_sample_count": len(indices),
                    }
                )
            ),
        )
        load_execution(record.path, execution_id, check_mtime=True)
        metadata = {
            "schema": ANALYSIS_SCHEMA,
            "analysis_id": analysis_id,
            "request_id": request_id,
            "run_id": record.data["run_id"],
            **payload,
            "input_sha256": _sha(record.path),
            "execution_sha256": _sha(root / "execution.json"),
            "artifacts": inventory(out, out.iterdir()),
            "software": software_identity(),
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "scope": SCOPE,  # the scope statement; earlier analyses keep their own
            "run_scope": run_scope(record.data),  # the run's own statement, or None if its record has none
        }
        marker(out / "analysis.json", metadata)
        fd = os.open(analyses, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return out
    except Exception:
        shutil.rmtree(out)
        raise


QUICK_RESULT = "quick_estimate.json"
QUICK_COLUMNS = (
    "run_id", "execution_id", "analysis_id", "execution_outcome", "execution_origin",
    "diagnostic", "method", "status", "case_id", "Fn", "U_mps", "Re", "S_m2", "S_source",
    "C_V", "C_shear", "C_viscous_pressure", "C_F_ITTC57", "one_plus_k", "C_W", "C_B", "C_TR",
    "C_T", "R_T_N", "C_T_measured", "difference_pct", "first_iteration_averaged",
    "last_iteration_averaged", "settled_at_iteration", "cells", "mesh_sha256", "conditions",
)


def _analyse_quick(record, root, execution, execution_id, request_id, payload, analyses,
                   diagnostic):
    """The analysis of a Quick estimate solve: its result (``quick_estimate.json``), the
    summary the interface reads, one table row, the force history and the report."""
    from shipcfd.quick_estimate import reading as qr
    from shipcfd.quick_estimate.result import build_result

    spec, manifest, quick = record.spec, record.manifest, record.quick
    outputs = root / "outputs"
    mesh_proof = root / "proofs/mesh-native-evidence.json"
    mesh_gate = (json.loads(mesh_proof.read_text()).get("mesh_gate")
                 if mesh_proof.is_file() else None)
    extra = []
    if execution["outcome"] != "completed":
        extra.append({"code": "solve_not_completed", "level": "blocking",
                      "text": f"The solve ended as {execution['outcome']}; this is a diagnostic "
                              "reading and states no estimate."})
    if execution.get("origin") == "cluster_import":
        extra.append({"code": "external_cluster_results", "level": "caution",
                      "text": "The solve ran on a cluster: its completion, mesh and settings "
                              "there are unverified; the transferred files were checked."})
    from shipcfd.quick_estimate.reading import fingerprint_of_inventory

    sealed = root / "proofs/native-mesh.json"
    mesh_identity = None
    if sealed.is_file():
        mesh_identity = fingerprint_of_inventory(json.loads(sealed.read_text())["files"])
        if mesh_identity is not None:
            mesh_identity["source"] = "the mesh sealed before the solve"
    if mesh_identity is None:
        extra.append({"code": "mesh_identity_unavailable", "level": "caution",
                      "text": "The preserved records hold no sealed inventory of the mesh the "
                              "solver read, so the result carries no mesh fingerprint."})
        mesh_identity = {"sha256": None, "source": "not recorded"}
    exp = record.experimental
    result = build_result(
        outputs,
        {"case_id": spec.case_id, "Fn": spec.Fn, "U": manifest.U_inlet,
         "L_pp": manifest.L_pp_used, "length_basis": manifest.length_basis,
         "B": manifest.B_computed, "T": manifest.T_used or manifest.T_computed,
         "S": record.S_used, "S_source": record.S_source, "rho_water": manifest.rho_water,
         "nu_water": manifest.nu_water, "Re": manifest.Re, "mesh_preset": spec.mesh_preset},
        declared_iterations=quick["declared_iterations"],
        hull_path=record.path.parent / "inputs/generated/constant/triSurface/hull.stl",
        hull_sha256=quick["prepared_hull_sha256"],
        mesh_gate=mesh_gate,
        yplus_estimate=execution["mesh_yplus_estimate"],
        measured=exp.C_T_e3 / 1000 if exp else None,
        extra_conditions=extra,
        mesh_identity=mesh_identity,
    )
    forces = qr.force_history(outputs)
    analysis_id = uuid.uuid4().hex
    out = analyses / analysis_id
    out.mkdir(parents=True)
    try:
        origin = execution.get("origin", "local")
        summary = finite_json({
            "analysis_id": analysis_id,
            "execution_id": execution_id,
            "run_id": record.data["run_id"],
            "method": "quick_estimate",
            "Fn": spec.Fn,
            "U": manifest.U_inlet,
            "execution_outcome": execution["outcome"],
            "execution_origin": origin,
            "configuration_provenance": (
                "executed configuration unverified; diagnostic cluster transfer"
                if origin == "cluster_import" else "local execution receipts"),
            "diagnostic": diagnostic or execution["outcome"] != "completed",
            "quick_estimate": result,
            "normalization": {"rho": manifest.rho_water, "nu": manifest.nu_water,
                              "length": manifest.L_pp_used,
                              "length_basis": manifest.length_basis,
                              "area": record.S_used, "area_basis": record.S_source},
            "numerical_uncertainty": "not evaluated",
            "mesh_yplus_estimate": execution["mesh_yplus_estimate"],
            "mesh_gate": mesh_gate,
        })
        _atomic_write(out / "summary.json", _json_bytes(summary))
        _atomic_write(out / QUICK_RESULT, _json_bytes(result))
        v, e, tot = result["viscous"], result["empirical"] or {}, result["total"] or {}
        comparison = result.get("comparison") or {}
        row = {
            "run_id": record.data["run_id"], "execution_id": execution_id,
            "analysis_id": analysis_id, "execution_outcome": execution["outcome"],
            "execution_origin": origin, "diagnostic": summary["diagnostic"],
            "method": "quick_estimate", "status": result["status"],
            "case_id": spec.case_id, "Fn": spec.Fn, "U_mps": manifest.U_inlet,
            "Re": manifest.Re, "S_m2": record.S_used, "S_source": record.S_source,
            **{k: v[k] for k in ("C_V", "C_shear", "C_viscous_pressure", "C_F_ITTC57",
                                 "one_plus_k")},
            **{k: e.get(k) for k in ("C_W", "C_B", "C_TR")},
            "C_T": tot.get("C_T"), "R_T_N": tot.get("R_T_N"),
            "C_T_measured": comparison.get("C_T_measured"),
            "difference_pct": (None if comparison.get("difference") is None
                               else 100 * comparison["difference"]),
            "first_iteration_averaged": result["solve"]["averaging"]["first_iteration"],
            "last_iteration_averaged": result["solve"]["averaging"]["last_iteration"],
            "settled_at_iteration": result["solve"]["settlement"].get("settled_at_iteration"),
            "cells": (result["mesh"].get("check") or {}).get("cells"),
            "mesh_sha256": (result["mesh"].get("fingerprint") or {}).get("sha256"),
            "conditions": " ".join(c["code"] for c in result["conditions"]),
        }
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, QUICK_COLUMNS)
        writer.writeheader()
        writer.writerow({k: "" if row[k] is None else row[k] for k in QUICK_COLUMNS})
        _atomic_write(out / "results.csv", stream.getvalue().encode())
        factor = 2.0 / (0.5 * manifest.rho_water * record.S_used * manifest.U_inlet ** 2)
        history = io.StringIO(newline="")
        writer = csv.writer(history)
        writer.writerow(["iteration", "Fx_half_N", "Fx_pressure_half_N", "Fx_shear_half_N",
                         "C_V", "C_viscous_pressure", "C_shear"])
        for f in forces:
            writer.writerow([f[0], f[1], f[4], f[7], -factor * f[1], -factor * f[4],
                             -factor * f[7]])
        _atomic_write(out / "history.csv", history.getvalue().encode())
        indices = display_indices(forces[:, [1, 4, 7]], 1200)
        _atomic_write(out / "trace.json", _json_bytes(finite_json({
            "x": "iteration",
            "iteration": forces[indices, 0],
            "C_V": -factor * forces[indices, 1],
            "C_viscous_pressure": -factor * forces[indices, 4],
            "C_shear": -factor * forces[indices, 7],
            "raw_sample_count": len(forces),
            "display_sample_count": len(indices),
        })))
        load_execution(record.path, execution_id, check_mtime=True)
        metadata = {
            "schema": ANALYSIS_SCHEMA,
            "analysis_id": analysis_id,
            "request_id": request_id,
            "run_id": record.data["run_id"],
            **payload,
            "input_sha256": _sha(record.path),
            "execution_sha256": _sha(root / "execution.json"),
            "artifacts": inventory(out, out.iterdir()),
            "software": software_identity(),
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "scope": SCOPE,
            "run_scope": run_scope(record.data),
        }
        marker(out / "analysis.json", metadata)
        fd = os.open(analyses, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return out
    except Exception:
        shutil.rmtree(out)
        raise


def display_indices(values, limit):
    values = np.asarray(values)
    if values.ndim == 1:
        values = values[:, None]
    if values.ndim != 2 or limit < 2 + 2 * values.shape[1]:
        raise ValueError("display limit must allow both extrema of every component")
    if len(values) <= limit:
        return np.arange(len(values))
    selected = {0, len(values) - 1}
    for part in np.array_split(
        np.arange(len(values)), (limit - 2) // (2 * values.shape[1])
    ):
        if len(part):
            for column in values.T:
                selected.update(
                    (
                        int(part[np.argmin(column[part])]),
                        int(part[np.argmax(column[part])]),
                    )
                )
    return np.asarray(sorted(selected))


def load_analysis(record_path, analysis_id):
    record = load_run_record(record_path)
    root = record.path.parent / "analyses" / identifier(analysis_id)
    data = read_marker(root / "analysis.json", ANALYSIS_SCHEMA)
    _, execution_root, _ = load_execution(record.path, data["execution_id"])
    if (
        data["analysis_id"] != analysis_id
        or data["run_id"] != record.data["run_id"]
        or data["input_sha256"] != _sha(record.path)
        or data["execution_sha256"] != _sha(execution_root / "execution.json")
    ):
        raise RunRecordError("analysis provenance does not match its execution")
    verify_files(root, data["artifacts"])
    if any(p.is_symlink() for p in root.rglob("*")):
        raise RunRecordError("linked analysis artifacts are not supported")
    if {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} != {
        f["path"] for f in data["artifacts"]
    } | {"analysis.json", "analysis.json.sha256"}:
        raise RunRecordError("analysis artifact set changed")
    return root, data


def reproduction_bundle(record_path, execution_id, analysis_id=None):
    command = command_name("execution_results")
    record, execution_root, execution = load_execution(
        record_path, execution_id, check_mtime=True
    )
    root = record.path.parent
    files = [record.path, record.path.with_suffix(".json.sha256")]
    files += [_owned(root, f["path"]) for f in record.data["inputs"]]
    files += [p for p in execution_root.rglob("*") if p.is_file()]
    if analysis_id:
        analysis_root, metadata = load_analysis(record.path, analysis_id)
        if metadata["execution_id"] != execution_id:
            raise RunRecordError("analysis belongs to another execution")
        files += [p for p in analysis_root.rglob("*") if p.is_file()]
    listing = inventory(root, files)
    if sum(item["size"] for item in listing) > 512 * 1024 * 1024:
        raise RunRecordError(
            "bundle exceeds the 512 MiB browser limit; retain the workspace files directly"
        )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in listing:
            archive.write(_owned(root, item["path"]), item["path"])
        archive.writestr(
            "bundle-manifest.json",
            _json_bytes(
                {
                    "schema": "shipcfd.run-bundle/1",
                    "run_id": record.data["run_id"],
                    "execution_id": execution_id,
                    "analysis_id": analysis_id,
                    "outcome": execution["outcome"],
                    "fields_reconstruction": execution.get("fields_reconstruction"),
                    "files": listing,
                    "full_volume_fields_included": False,
                }
            ),
        )
        archive.writestr(
            "REPRODUCE.txt",
            (
                f"{FULL_NAME}: reproduction bundle of run {record.data['run_id']}\n"
                + "\n".join(run_scope_lines(record.data)) + "\n\n"
                "Use the version of " + NAME + " that wrote this bundle, with its dependency lock. This bundle includes frozen inputs, raw diagnostic histories and selected analyses, not volume fields.\n"
                + (
                    "Cluster export/import proofs and any recorded input checkpoint are included. Generated mesh, initial/continued fields, solver completion and the configuration actually executed remotely remain unverified. These results are diagnostic.\n"
                    if execution.get("origin") == "cluster_import"
                    else "Accepted local mesh inputs and the available records of the local execution are included.\n"
                )
                + f"After extracting to a new directory, run: {command} verify-bundle EXTRACTED_DIRECTORY --restore-timestamps\n"
                f"To create another averaging revision: {command} analyse EXTRACTED_DIRECTORY/input.json {execution_id} --start SECONDS"
                + (" --diagnostic" if execution["outcome"] != "completed" else "")
                + "\n"
                + f"To prepare fresh simulation inputs: {command} replay-bundle EXTRACTED_DIRECTORY NEW_RUNS_DIRECTORY\n"
                "Never resume this archived execution in place. SHA-256 checks detect changes, not publisher authenticity.\n"
                "Execution outcome: "
                + execution["outcome"]
                + ". Completion is not numerical validation.\n"
                + (
                    "Reconstructed mesh and fields: unavailable ("
                    + execution["fields_reconstruction"]["detail"]
                    + "); this does not change the execution outcome.\n"
                    if (execution.get("fields_reconstruction") or {}).get("status")
                    == "unavailable"
                    else ""
                )
            ),
        )
    verify_files(root, listing, check_mtime=True)
    return output.getvalue()


def verify_bundle(directory, *, restore_timestamps=False):
    """Check every listed byte before restoring restart-order timestamps."""
    directory = Path(directory).resolve()
    data = json.loads((directory / "bundle-manifest.json").read_text())
    if data.get("schema") != "shipcfd.run-bundle/1":
        raise RunRecordError("unsupported run bundle")
    listing = data["files"]
    verify_files(directory, listing)
    if any(p.is_symlink() for p in directory.rglob("*")):
        raise RunRecordError("bundle must not contain links")
    if any(
        type(f["mtime_ns"]) is not int or not 0 <= f["mtime_ns"] < 2**63
        for f in listing
    ):
        raise RunRecordError("invalid bundle timestamps")
    record = load_run_record(directory / "input.json")
    if record.data["run_id"] != data["run_id"]:
        raise RunRecordError("bundle identity does not match the run")
    load_execution(record.path, data["execution_id"])
    if data.get("analysis_id"):
        load_analysis(record.path, data["analysis_id"])
    if restore_timestamps:
        for item in listing:
            file = _owned(directory, item["path"])
            os.utime(file, ns=(file.stat().st_atime_ns, item["mtime_ns"]))
        verify_files(directory, listing, check_mtime=True)
    return data


def main(argv=None):
    import argparse

    from shipcfd.run_record import prepare_run

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser(
        "verify-bundle",
        help="Verify extracted hashes and optionally restore timestamps",
    )
    verify.add_argument("directory", type=Path)
    verify.add_argument("--restore-timestamps", action="store_true")
    analyse = commands.add_parser(
        "analyse", help="Create an analysis from a preserved execution"
    )
    analyse.add_argument("record", type=Path)
    analyse.add_argument("execution_id")
    analyse.add_argument("--start", type=float)
    analyse.add_argument("--diagnostic", action="store_true")
    replay = commands.add_parser(
        "replay-bundle", help="Prepare fresh inputs; do not launch or resume a solver"
    )
    replay.add_argument("directory", type=Path)
    replay.add_argument("new_runs_directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify-bundle":
            data = verify_bundle(
                args.directory, restore_timestamps=args.restore_timestamps
            )
            print(f"Verified {len(data['files'])} files for run {data['run_id']}")
        elif args.command == "analyse":
            print(
                analyse_execution(
                    args.record,
                    args.execution_id,
                    t_start=args.start,
                    diagnostic=args.diagnostic,
                )
            )
        else:
            verify_bundle(args.directory)
            record = load_run_record(args.directory.resolve() / "input.json")
            if args.new_runs_directory.resolve().is_relative_to(
                args.directory.resolve()
            ):
                raise RunRecordError("fresh runs must be outside the archived bundle")
            selection = record.data["selection"]
            print(
                prepare_run(
                    record.path.parent / "inputs/config.yaml",
                    selection["case_id"],
                    selection["speed_index"],
                    args.new_runs_directory,
                )
            )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Cannot complete {args.command}: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
