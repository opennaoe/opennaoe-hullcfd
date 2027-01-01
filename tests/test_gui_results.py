# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""HTTP execution-to-report path with explicitly synthetic solver utilities."""

from __future__ import annotations

import io
import json
import re
import threading
import uuid
import zipfile

import pytest

from shipcfd.execution_results import load_analysis
from shipcfd.gui.__main__ import Server
from shipcfd.gui.workspace import PreparationWorkspace
from tests.test_local_gui import authorized, form, http, request  # noqa: F401 (form is a fixture)
from tests.test_native_runtime import eventually

pytest_plugins = ("tests.test_native_runtime",)


def test_close_requires_mutation_authority_and_stops_server(tmp_path):
    workspace = PreparationWorkspace(tmp_path / "close workspace")
    server = Server(workspace)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        assert http(server, "/api/v1/close", method="POST", body="{}")[0] == 403
        headers = authorized(server)
        missing = {
            key: value for key, value in headers.items() if key != "Authorization"
        }
        assert (
            http(server, "/api/v1/close", method="POST", body="{}", headers=missing)[0]
            == 401
        )
        assert (
            http(
                server,
                "/api/v1/close",
                method="POST",
                body='{"extra":1}',
                headers=headers,
            )[0]
            == 422
        )
        code, _, body = http(
            server, "/api/v1/close", method="POST", body="{}", headers=headers
        )
        assert code == 200 and json.loads(body) == {"closing": True}
        thread.join(5)
        assert not thread.is_alive()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        workspace.close()


@pytest.fixture
def completed_service(native, form, tmp_path):
    native.environment["CFD_WRITE_FORCES"] = "1"
    form.update(mesh_preset="fine-fs-coarse", fn_sweep=[0.2181])
    workspace = PreparationWorkspace(tmp_path / "workspace")
    run = workspace.prepare(request(form))["runs"][0]
    server = Server(workspace, runtime=native)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    operation = {
        "action": "run",
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
    }
    assert (
        http(
            server,
            "/api/v1/jobs",
            method="POST",
            body=json.dumps(operation),
            headers=authorized(server),
        )[0]
        == 200
    )
    eventually(lambda: list(workspace.path.rglob("analysis.json")), 20)
    yield server, run
    server.shutdown()
    server.server_close()
    thread.join(5)
    workspace.close()


def test_gui_full_history_analysis_and_authenticated_exports(completed_service):
    server, run = completed_service
    code, _, body = http(server, headers=authorized(server))
    state = json.loads(body)
    assert code == 200 and state["analyses"][0]["R_T"] == 100
    assert state["jobs"][0]["simulation_time_s"] == 10
    assert state["jobs"][0]["elapsed_wall_s"] >= 0
    analysis = state["analyses"][0]["analysis_id"]
    url = f"/api/v1/result?run_id={run['run_id']}&analysis_id={analysis}"
    code, _, body = http(server, url, headers=authorized(server))
    result = json.loads(body)
    assert code == 200 and result["summary"]["post"]["R_T"] == 100
    assert result["trace"]["raw_sample_count"] == 1200
    assert result["summary"]["numerical_uncertainty"] == "not evaluated"
    for kind, extension in (
        ("csv", "csv"),
        ("history", "csv"),
        ("report", "pdf"),
        ("report-html", "html"),
        ("bundle", "zip"),
    ):
        url = f"/api/v1/download?run_id={run['run_id']}&analysis_id={analysis}&kind={kind}"
        assert http(server, url)[0] == 401
        status, headers, body = http(server, url, headers=authorized(server))
        assert status == 200 and f".{extension}" in headers["Content-Disposition"]
        if kind == "history":
            assert len(body.splitlines()) == 1201
        elif kind == "bundle":
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                assert "bundle-manifest.json" in archive.namelist()
        elif kind == "report":
            # A PDF made at export.
            assert headers["Content-Type"].startswith("application/pdf") and body.startswith(b"%PDF-")
            assert b"Saved result; Time-domain simulation; recorded solve outcome: completed" in body
        elif kind == "report-html":
            # The report as a web page a screen reader can follow, made
            # from the same composition as the PDF, which is not tagged. The analysis's own
            # report.html is read and not changed.
            assert headers["Content-Type"].startswith("text/html")
            assert b'<html lang="en">' in body and b'<img src="data:image/png;base64,' in body
            target = re.search(rb'<h2 id="(part-[0-9]+)">2 Results</h2>', body)
            assert target and b'href="#' + target[1] + b'">2 Results</a>' in body
            assert b"Total resistance R<sub>T</sub> (full hull)" in body and b"It supports learning, teaching" in body
            saved, _ = load_analysis(server.execution.results.record(run["run_id"]).path, analysis)
            assert body != (saved / "report.html").read_bytes() and b"Recorded execution" in (saved / "report.html").read_bytes()


def test_gui_analysis_is_versioned_and_invalid_window_is_actionable(completed_service):
    server, run = completed_service
    operation = {
        "run_id": run["run_id"],
        "input_sha256": run["input_sha256"],
        "request_id": uuid.uuid4().hex,
        "t_start": 6,
        "diagnostic": False,
    }
    for _ in range(2):
        code, _, body = http(
            server,
            "/api/v1/analysis",
            method="POST",
            body=json.dumps(operation),
            headers=authorized(server),
        )
        assert code == 200
        assert json.loads(body)["summary"]["post"]["averaging_window_start"] >= 6
    assert len(list(server.workspace.path.rglob("analysis.json"))) == 2
    operation.update(request_id=uuid.uuid4().hex, t_start=20)
    code, _, body = http(
        server,
        "/api/v1/analysis",
        method="POST",
        body=json.dumps(operation),
        headers=authorized(server),
    )
    assert code == 422 and b"error" in body
    assert len(list(server.workspace.path.rglob("analysis.json"))) == 2


def test_gui_rejects_cross_run_artifact_and_path_parameters(completed_service):
    server, run = completed_service
    for path in (
        f"/api/v1/download?run_id={run['run_id']}&kind=../../input.json",
        f"/api/v1/result?run_id={run['run_id']}&analysis_id=../../input",
        f"/api/v1/download?run_id={run['run_id']}&kind=csv&filename=/etc/passwd",
        f"/api/v1/download?run_id={run['run_id']}&kind=csv&kind=bundle",
    ):
        assert http(server, path, headers=authorized(server))[0] == 409


def test_volume_and_dimensional_speed_resolve_with_computed_length(form, tmp_path):
    form.update(
        draught=None, volume=2.0, length=None, speed_unit="m/s", fn_sweep=[1.5, 2.0]
    )
    workspace = PreparationWorkspace(tmp_path)
    try:
        result = workspace.prepare(request(form))
        for run, speed in zip(result["runs"], (1.5, 2.0)):
            assert run["U"] == pytest.approx(speed)
            assert run["length_basis"] == "L_WL"
            assert 0 < run["draught"] < 1
            assert run["Fn"] == pytest.approx(speed / (9.81 * run["length"]) ** 0.5)
        workspace.close()
        workspace = PreparationWorkspace(tmp_path)
        assert len(workspace.state()["runs"]) == 2
    finally:
        workspace.close()
