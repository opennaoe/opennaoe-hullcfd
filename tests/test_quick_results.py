# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Quick reader, component accounting and case selection. No solver is run."""

import csv
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shipcfd import execution_results, methods
from shipcfd.gui import projects, quick_results, results, storage
from shipcfd.gui.workspace import InputError


def quick_fixture():
    """Synthetic arithmetic example. Re = 10^7, C_F = .003 and dynamic force = 10 kN."""
    run = dict(
        method=methods.QUICK_ESTIMATE,
        run_id="1" * 32,
        input_sha256="d" * 64,
        Fn=2 / (9.81 * 5) ** 0.5,
        U=2,
        length=5,
        length_basis="L_pp",
        area=5,
        area_basis="reference",
        record="revisions/old/quick/input.json",
    )
    meta = dict(
        run_id=run["run_id"],
        analysis_id="2" * 32,
        execution_id="3" * 32,
        input_sha256=run["input_sha256"],
        created_utc="2026-12-20T12:00:00+00:00",
        schema=execution_results.ANALYSIS_SCHEMA,
    )
    summary = dict(
        method=run["method"],
        run_id=run["run_id"],
        analysis_id=meta["analysis_id"],
        execution_id=meta["execution_id"],
        execution_origin="local",
        execution_outcome="completed",
        Fn=run["Fn"],
        U=2,
        diagnostic=False,
        normalization=dict(
            length=5,
            length_basis="L_pp",
            area=5,
            area_basis="reference",
            rho=1000,
            nu=1e-6,
        ),
        post=dict(C_T=0.004, R_T=40),
        quick_estimate=dict(
            C_V=0.0033,
            C_shear=0.0027,
            C_viscous_pressure=0.0006,
            C_F_ITTC57=0.003,
            one_plus_k=1.1,
            C_W=0.0005,
            C_B=0.00015,
            C_TR=0.00005,
            solve=dict(samples=4000),
            iteration_start=3001,
            iteration_end=4000,
            bulb_rule=dict(h_B_capped=True),
            usable_for_estimate=True,
        ),
    )
    trace = dict(
        x="iteration",
        raw_sample_count=4000,
        display_sample_count=4,
        iteration=[1, 3001, 3500, 4000],
        C_V=[0.005, 0.00331, 0.0033, 0.00329],
        C_shear=[0.004, 0.0027, 0.0027, 0.0027],
        C_viscous_pressure=[0.001, 0.00061, 0.0006, 0.00059],
    )
    return run, meta, summary, trace


def test_saved_method_with_legacy_default():
    assert (
        quick_results.check_summary({}, {}, {"post": {"C_V": 0.0027}})
        == methods.TIME_DOMAIN
    )
    run, meta, result, _ = quick_fixture()
    assert quick_results.check_summary(run, meta, result) == methods.QUICK_ESTIMATE
    for s in (result, {**result, "method": methods.TIME_DOMAIN}):
        with pytest.raises(InputError):
            quick_results.check_summary({}, meta, s)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("run", "method", methods.TIME_DOMAIN),
        ("meta", "input_sha256", "e" * 64),
        ("meta", "analysis_id", "4" * 32),
        ("summary", "execution_id", None),
        ("summary", "method", None),
        ("summary", "U", 1),
        ("summary", "Fn", 0.15),
        ("summary", "diagnostic", True),
        ("summary", "execution_origin", "cluster_import"),
        ("summary", "execution_outcome", "cancelled"),
        ("summary", "quick_estimate", None),
        ("normalization", "area", 2.5),
        ("normalization", "length_basis", "L_wl"),
        ("normalization", "nu", 0),
        ("normalization", "rho", float("inf")),
        ("post", "C_T", 0.007),
        ("post", "R_T", 20),
        ("quick_estimate", "C_V", 0.0027),
        ("quick_estimate", "C_shear", 0.0033),
        ("quick_estimate", "C_viscous_pressure", True),
        ("quick_estimate", "C_F_ITTC57", 0.0027),
        ("quick_estimate", "one_plus_k", 0.1),
        ("quick_estimate", "C_W", float("nan")),
        ("quick_estimate", "C_B", -0.001),
        ("quick_estimate", "C_TR", 0),
        ("quick_estimate", "bulb_rule", {}),
        ("quick_estimate", "usable_for_estimate", False),
        ("quick_estimate", "iteration_start", 4000),
        ("quick_estimate", "iteration_end", 4000.5),
    ],
)
def test_inconsistent_records(section, field, value):
    run, meta, summary, _ = quick_fixture()
    targets = {"run": run, "meta": meta, "summary": summary, **summary}
    targets[section][field] = value
    with pytest.raises(InputError):
        quick_results.check_summary(run, meta, summary)


@pytest.mark.parametrize(
    ("key", "values"),
    [
        ("iteration", [1, 3001, 3500, 3999]),
        ("iteration", [1, 3001, 3001, 4000]),
        ("iteration", [3500, 3600, 3900, 4000]),
        ("iteration", [True, 3001, 3500, 4000]),
        ("C_shear", [1]),
        ("C_viscous_pressure", None),
        ("C_V", [0.005, 0.00331, float("inf"), 0.00329]),
        ("C_V", [0.005, 0.00331, 0.0033, 0.004]),
    ],
)
def test_wrong_history(key, values):
    _, _, summary, trace = quick_fixture()
    trace[key] = values
    with pytest.raises(InputError):
        quick_results.check_trace(summary, trace)


def saved(tmp_path):
    run, meta, summary, trace = quick_fixture()
    path = tmp_path / run["record"]
    root = path.parent / "analyses" / meta["analysis_id"]
    root.mkdir(parents=True)
    path.write_text("synthetic input")
    meta["input_sha256"] = run["input_sha256"] = results._sha(path)
    execution = path.parent / "executions" / meta["execution_id"]
    (execution / "proofs").mkdir(parents=True)
    termination = {"processes_stopped": True}
    (execution / "proofs/job.json").write_text(
        json.dumps(
            dict(
                job_id=run["run_id"],
                outcome="completed",
                result=termination,
            )
        )
    )
    receipt = execution / "execution.json"
    execution_results.marker(
        receipt,
        dict(
            run_id=run["run_id"],
            execution_id=meta["execution_id"],
            schema=execution_results.EXECUTION_SCHEMA,
            input_sha256=run["input_sha256"],
            outcome="completed",
            termination=termination,
            files=execution_results.inventory(
                execution, [execution / "proofs/job.json"]
            ),
        ),
    )
    meta["execution_sha256"] = results._sha(receipt)
    run.update(
        recipe_id="quick-estimate/1",
        prepared_hull_sha256="f" * 64,
        declared_iterations=4000,
    )
    v = summary.pop("quick_estimate")
    total = summary.pop("post")
    summary["quick_estimate"] = dict(
        schema="shipcfd.quick-estimate/1",
        recipe_id=run["recipe_id"],
        method=run["method"],
        status="estimate",
        conditions=[],
        prepared_hull_sha256=run["prepared_hull_sha256"],
        identity=dict(
            Fn=run["Fn"],
            U=2,
            L_pp=5,
            S=5,
            S_source="reference",
            length_basis="L_pp",
            Re=1e7,
            rho_water=1000,
            nu_water=1e-6,
        ),
        solve=dict(
            eligible=True,
            usable_for_estimate=True,
            declared_iterations=4000,
            samples=4000,
            averaging=dict(
                first_iteration=3001.0, last_iteration=4000.0, iterations=1000
            ),
            completeness=dict(complete=True, final_two_windows_contiguous=True),
            settlement=dict(
                window=1000, settled_at_end=True, components=dict(settled_at_end=True)
            ),
        ),
        viscous={
            k: v[k]
            for k in (
                "C_V",
                "C_shear",
                "C_viscous_pressure",
                "C_F_ITTC57",
                "one_plus_k",
            )
        },
        empirical={k: v[k] for k in ("C_W", "C_B", "C_TR")},
        bulb=v["bulb_rule"],
        total=dict(C_T=total["C_T"], R_T_N=total["R_T"]),
    )
    (root / "results.csv").write_text("C_T,R_T_N,C_V,C_shear\n0.004,40,0.0033,0.0027\n")
    (root / "history.csv").write_text("iteration,C_V\n1,0.005\n")
    (root / "summary.json").write_text(json.dumps(summary))
    (root / "trace.json").write_text(json.dumps(trace))
    meta["artifacts"] = execution_results.inventory(root, root.iterdir())
    execution_results.marker(root / "analysis.json", meta)
    manager = results.ResultsManager(
        SimpleNamespace(path=tmp_path, runs=[run], _tombstones=set()), None
    )
    return manager, run, path, root, meta


def test_quick_catalogue_excludes_damaged_history(tmp_path):
    manager, run, _, root, _ = saved(tmp_path)
    assert manager.catalogue([run])["analyses"][0]["method"] == methods.QUICK_ESTIMATE
    (root / "trace.json").write_text("{}")
    data = manager.catalogue([run])
    assert data["analyses"] == [] and run["run_id"] in data["analysis_errors"]


@pytest.mark.parametrize(
    "outcome,origin", [("cancelled", "local"), ("completed", "cluster_import")]
)
def test_quick_catalogue_checks_receipt_even_with_matching_checksums(
    tmp_path, outcome, origin
):
    manager, run, path, root, meta = saved(tmp_path)
    receipt = path.parent / "executions" / meta["execution_id"] / "execution.json"
    data = json.loads(receipt.read_text())
    data.update(outcome=outcome, origin=origin)
    execution_results.marker(receipt, data)
    meta["execution_sha256"] = results._sha(receipt)
    execution_results.marker(root / "analysis.json", meta)
    catalogue = manager.catalogue([run])
    assert catalogue["analyses"] == []
    assert "completed local solve" in catalogue["analysis_errors"][run["run_id"]]


def reports(monkeypatch):
    """Stand in for the two writers of the report; the folders whose reports were made."""
    from shipcfd import report_pdf

    made = []
    monkeypatch.setattr(report_pdf, "render_pdf", lambda root, record, **names: made.append(root) or b"%PDF-")
    monkeypatch.setattr(report_pdf, "render_html", lambda root, record, **names: made.append(root) or b"<!DOCTYPE html>")
    return made


def test_reader_csv_and_legacy_export_guard(tmp_path, monkeypatch):
    manager, run, path, root, meta = saved(tmp_path)
    # Stand in for the prepared hull. Exercise the real execution and analysis readers.
    monkeypatch.setattr(
        results, "load_run_record", lambda p: SimpleNamespace(path=path)
    )
    monkeypatch.setattr(
        execution_results,
        "load_run_record",
        lambda p: SimpleNamespace(path=path, data=run),
    )
    ids = run["run_id"], meta["analysis_id"]
    assert manager.result(*ids)["trace"]["iteration"][-1] == 4000
    raw, mime, name = manager.download(*ids, "csv")
    assert mime == "text/csv" and name.endswith("-quick-results.csv")
    (row,) = csv.DictReader(raw.decode().splitlines())
    assert float(row["C_T"]) == 0.004 and float(row["R_T_N"]) == 40
    assert float(row["C_V"]) == 0.0033 and float(row["C_shear"]) == 0.0027
    assert manager.download(*ids, "history")[0] == (root / "history.csv").read_bytes()
    made = reports(monkeypatch)
    assert manager.download(*ids, "report") == (b"%PDF-", "application/pdf", f"{ids[0][:12]}-quick-report.pdf")
    page, mime, name = manager.download(*ids, "report-html")
    assert (page, name) == (b"<!DOCTYPE html>", f"{ids[0][:12]}-quick-report.html") and mime.startswith("text/html")
    assert made == [root, root]
    with pytest.raises(InputError, match="Quick estimate"):
        manager.download(*ids, "bundle")
    with pytest.raises(InputError, match="iteration"):
        manager.analyse(
            dict(
                run_id=ids[0],
                input_sha256=run["input_sha256"],
                request_id="f" * 32,
                t_start=1,
                diagnostic=False,
            )
        )


@pytest.mark.parametrize("damaged", [False, True])
def test_quick_case_folder_and_saved_project(tmp_path, monkeypatch, damaged):
    from tests.test_local_gui import form

    manager, run, path, root, meta = saved(tmp_path)
    reports(monkeypatch)
    run.update(
        case_id=run["run_id"],
        case_version=1,
        display_name="Synthetic_Quick",
        solver_settings={},
    )
    for module in (projects, results, execution_results, storage):
        monkeypatch.setattr(
            module, "load_run_record", lambda p: SimpleNamespace(path=p, data=run)
        )
    revision = run["record"].split("/")[1]
    workspace = manager.workspace
    workspace.current = revision
    workspace.requests = {"test": {"revision": revision}}
    workspace.state = lambda: {"runs": [run]}
    settings = form.__wrapped__()
    settings.update(
        method=methods.QUICK_ESTIMATE, length=run["length"], fn_sweep=[run["Fn"]]
    )
    (tmp_path / "revisions" / revision / "entered.json").write_text(
        json.dumps({"input": settings})
    )
    job = dict(
        phase="solve",
        status="finished",
        active_attempt="test/solve",
        result={"processes_stopped": True},
    )
    (tmp_path / "test/solve/case").mkdir(parents=True)
    execution = SimpleNamespace(
        workspace=workspace,
        results=manager,
        projects=projects.ProjectDocuments(workspace),
        queue={run["run_id"]: job},
    )
    folders = storage.WorkspaceStorage(execution)
    request = dict(
        stage="results",
        run_id=run["run_id"],
        input_sha256=run["input_sha256"],
        analysis_id=meta["analysis_id"],
    )
    if damaged:
        summary = json.loads((root / "summary.json").read_text())
        summary["quick_estimate"]["total"]["R_T_N"] = 20
        (root / "summary.json").write_text(json.dumps(summary))
        meta["artifacts"] = execution_results.inventory(
            root, [root / item["path"] for item in meta["artifacts"]]
        )
        execution_results.marker(root / "analysis.json", meta)
        with pytest.raises(InputError, match="newtons"):
            folders.save(request)
        assert not (tmp_path / "cases").exists()
        return

    original = (root / "summary.json").read_bytes()
    for _ in range(2):
        reply = folders.save(request)
        assert reply["saved"] and "warning" not in reply
        directory = Path(reply["folder"]["path"])
        assert directory.name == "Results-" + meta["analysis_id"][:12]
        direct = manager.download(run["run_id"], meta["analysis_id"], "csv")[0]
        assert (directory / "results.csv").read_bytes() == direct
        assert {f.name for f in directory.iterdir()} == {
            storage.MARKER,
            "results.csv",
            "history.csv",
            "report.pdf",
            "report.html",
        }
        for name in ("Case-files.txt", "Solver-files.txt"):
            guide = (directory.parent / name).read_text()
            assert (
                "Quick estimate" in guide
                and ("report.pdf" in guide) == (name == "Case-files.txt")
                and "alpha.water" not in guide
            )
        loaded = json.loads(Path(reply["saved_file"]).read_text())
        execution.projects._validate(loaded)
        assert loaded["input"]["method"] == methods.QUICK_ESTIMATE
        assert (root / "summary.json").read_bytes() == original


def test_no_estimate_stays_off_the_curve_and_explains_why(tmp_path):
    manager, run, _, root, meta = saved(tmp_path)
    summary = json.loads((root / "summary.json").read_text())
    summary["quick_estimate"].update(
        status="no_estimate",
        total=None,
        conditions=[
            dict(
                code="force_not_settled",
                level="blocking",
                text="Forces are still changing.",
            )
        ],
    )
    (root / "summary.json").write_text(json.dumps(summary))
    meta["artifacts"] = execution_results.inventory(
        root, [root / item["path"] for item in meta["artifacts"]]
    )
    execution_results.marker(root / "analysis.json", meta)
    data = manager.catalogue([run])
    assert not data["analyses"]
    assert "Forces are still changing." in data["analysis_errors"][run["run_id"]]
