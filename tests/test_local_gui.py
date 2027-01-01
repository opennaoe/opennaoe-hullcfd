# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Actual preparation, revision recovery and the loopback HTTP boundary."""

from __future__ import annotations

import base64
import copy
import json
import shutil
import threading
import uuid
from http.client import HTTPConnection

import pytest

from shipcfd.gui.__main__ import MAX_BODY, Server
from shipcfd.gui.assets import STATIC, document
from shipcfd.gui.workspace import (
    Conflict,
    InputError,
    PreparationWorkspace,
    config_from_input,
)
from shipcfd.run_record import load_run_record
from tests._wigley import wigley_mesh


@pytest.fixture
def form():
    return {
        "filename": "wigley-example.obj",
        "hull_base64": base64.b64encode(
            (STATIC / "wigley-example.obj").read_bytes()
        ).decode(),
        "units_to_metres": 1,
        "scale_denominator": 1,
        "orientation": "bow_at_x0_aft",
        "draught": 0.625,
        "length": 10,
        "rho": 1000,
        "nu": 1e-6,
        "fn_sweep": [0.2181, 0.2184],
        "mesh_preset": "coarse",
        "n_cores": 1,
        "end_time": 10,
        "write_interval": 1,
    }


def request(form, parent=None):
    return {"request_id": uuid.uuid4().hex, "expected_revision": parent, "input": form}


@pytest.fixture
def workspace(tmp_path):
    ws = PreparationWorkspace(tmp_path)
    yield ws
    ws.close()


def test_actual_preparation_reopens_exact_speeds_and_full_sweep(form, tmp_path):
    ws = PreparationWorkspace(tmp_path)
    submitted = request(form)
    result = ws.prepare(submitted)
    assert ws.prepare(submitted) == result
    assert len(list(ws.revisions.glob("*/revision.json"))) == 1
    assert len({run["run_id"] for run in result["runs"]}) == 2
    for run, fn in zip(result["runs"], form["fn_sweep"]):
        assert run["Fn"] == fn
        assert run["Fn_max"] == 0.2184
        assert run["U"] == pytest.approx(fn * (9.81 * 10) ** 0.5)
        assert run["execution"] == "not_started"
        frozen = load_run_record(tmp_path / run["record"])
        assert frozen.spec.Fn == fn
        assert (frozen.case_dir / "system" / "controlDict").is_file()
        assert not list(frozen.case_dir.glob("log.*"))
    ws.close()
    ws = PreparationWorkspace(tmp_path)
    try:
        assert ws.state() == result
        assert ws.prepare(submitted) == result
        with pytest.raises(Conflict, match="another tab"):
            ws.prepare(request(form))
        changed = copy.deepcopy(submitted)
        changed["input"]["rho"] = 998
        with pytest.raises(Conflict, match="different inputs"):
            ws.prepare(changed)
    finally:
        ws.close()


def test_real_millimetre_reduction_does_not_scale_draught_twice(form, workspace):
    # An asymmetric, closed fixture exercises the real orientation check.
    mesh = wigley_mesh(L=10, B=1, T=0.625, D=1, nx=41, nz_below=12, nz_above=4)
    mesh.vertices[:, 1] *= 0.6 + 0.4 * mesh.vertices[:, 0] / 10
    mesh.vertices *= 1000
    form.update(
        hull_base64=base64.b64encode(mesh.export(file_type="obj").encode()).decode(),
        units_to_metres=0.001,
        scale_denominator=10,
        length=1,
        draught=0.0625,
        fn_sweep=[0.2],
    )
    run = workspace.prepare(request(form))["runs"][0]
    assert run["length"] == pytest.approx(1)
    assert run["draught"] == pytest.approx(0.0625)
    assert run["U"] == pytest.approx(0.2 * (9.81 * 1) ** 0.5)
    frozen = load_run_record(workspace.path / run["record"])
    assert frozen.spec.scale_factor == 0.0001
    assert frozen.spec.orientation_check is True


def test_computed_length_retains_waterline_basis(form, workspace):
    form.update(length=None, fn_sweep=[0.2])
    run = workspace.prepare(request(form))["runs"][0]
    assert run["length_basis"] == "L_WL"
    assert run["length"] > 0


def test_single_writer_and_changed_summary_fail_closed(form, workspace):
    with pytest.raises(Conflict, match="already open"):
        PreparationWorkspace(workspace.path)
    workspace.prepare(request(form))
    workspace.runs[0]["U"] += 1
    with pytest.raises(InputError, match="summary has changed"):
        workspace.state()


def test_unpublished_preparation_is_never_recovered_as_success(
    form, workspace, monkeypatch
):
    def fail(*args, **kwargs):
        raise ValueError("geometry failure")

    monkeypatch.setattr("shipcfd.gui.workspace.prepare_run", fail)
    with pytest.raises(ValueError, match="geometry failure"):
        workspace.prepare(request(form))
    assert workspace.state() == {"revision": None, "runs": []}
    assert not list(workspace.revisions.iterdir())


def test_changed_revision_request_is_rejected_on_reopen(form, tmp_path):
    ws = PreparationWorkspace(tmp_path)
    result = ws.prepare(request(form))
    ws.close()
    entered = tmp_path / "revisions" / result["revision"] / "entered.json"
    entered.write_text(entered.read_text() + "\n")
    with pytest.raises(InputError, match="revision has changed"):
        PreparationWorkspace(tmp_path)


@pytest.mark.parametrize(
    "field,value",
    [
        ("filename", "../hull.obj"),
        ("filename", "hull\\file.stl"),
        ("rho", float("nan")),
        ("rho", 10**400),
        ("nu", True),
        ("scale_denominator", 0.1),
        ("fn_sweep", [0.2, 0.2]),
        ("fn_sweep", [float("inf")]),
        ("n_cores", True),
        ("n_cores", 1.5),
        ("write_interval", 11),
        ("hull_base64", "not base64"),
        ("orientation", "guess"),
    ],
)
def test_invalid_form_is_rejected_before_files(form, workspace, field, value):
    form[field] = value
    with pytest.raises((InputError, ValueError)):
        workspace.prepare(request(form))
    assert not list(workspace.revisions.iterdir())


def test_only_exact_shipped_example_skips_asymmetric_bow_check(form):
    _, cfg = config_from_input(form)
    assert cfg["cases"][0]["orientation_check"] is False
    form["hull_base64"] = base64.b64encode(b"# different surface").decode()
    _, cfg = config_from_input(form)
    assert "orientation_check" not in cfg["cases"][0]


@pytest.mark.parametrize("line_ending", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_browser_example_preserves_shipped_bytes_and_prepares(form, tmp_path, monkeypatch, line_ending):
    from shipcfd.gui import assets, numerical_guidance
    from shipcfd.gui import workspace as workspace_module

    static = tmp_path / "static"
    shutil.copytree(STATIC, static)
    example = static / "wigley-example.obj"
    shipped = example.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", line_ending)
    example.write_bytes(shipped)
    for module in (assets, numerical_guidance, workspace_module):
        monkeypatch.setattr(module, "STATIC", static)
    page = assets.fragment(demo=False)
    encoded = page.split("window.shipcfdExample = ", 1)[1]
    browser_text, _ = json.JSONDecoder().raw_decode(encoded)
    browser_bytes = browser_text.encode("utf-8")
    assert browser_bytes == shipped
    form["hull_base64"] = base64.b64encode(browser_bytes).decode()
    _, config = config_from_input(form)
    assert config["cases"][0]["orientation_check"] is False
    ws = PreparationWorkspace(tmp_path / "workspace")
    try:
        result = ws.prepare(request(form))
        assert len(result["runs"]) == 2
        for run in result["runs"]:
            record = load_run_record(ws.path / run["record"])
            assert record.spec.orientation_check is False
            assert any(note.startswith("Symmetric Wigley example:")
                       for note in numerical_guidance.preparation_notes(record))
    finally:
        ws.close()


@pytest.fixture
def service(workspace):
    server = Server(workspace)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def http(server, path="/api/v1/state", *, method="GET", body=None, headers=None):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        connection.close()


def authorized(server):
    return {
        "Authorization": f"Bearer {server.token}",
        "Origin": server.origin,
        "Content-Type": "application/json",
    }


def test_state_poll_waits_for_a_complete_results_catalogue(service):
    poll = "/api/v1/state?wait_for_results=0"
    headers = authorized(service)
    with service.execution.results.lock:
        assert http(service, poll)[0] == 401
        for _ in range(2):
            status, _, data = http(service, poll, headers=headers)
            assert status == 202 and json.loads(data) == {"pending": "results"}
        assert http(service, "/api/v1/health", headers=headers)[0] == 200
        assert service.execution.lock.acquire(blocking=False)
        service.execution.lock.release()
    for path in (poll, "/api/v1/state"):
        status, _, data = http(service, path, headers=headers)
        assert status == 200
        snapshot = json.loads(data)
        assert "pending" not in snapshot and snapshot["revision"] is None
        assert snapshot["runs"] == snapshot["analyses"] == snapshot["jobs"] == []


def test_hosted_acceptance_prepares_browser_example_through_http(service):
    from tests.acceptance.browser_example import check_browser_example

    result = check_browser_example(
        f"http://127.0.0.1:{service.server_address[1]}/#session={service.token}"
    )
    assert result["passed"] is True and result["prepared_runs"] == 2
    assert result["solver_executed"] is False
    assert result["browser_example_bytes"] == (STATIC / "wigley-example.obj").stat().st_size


def test_http_prepares_real_input_and_does_not_enable_execution(service, form):
    assert service.server_address[0] == "127.0.0.1"
    code, headers, body = http(service, "/")
    assert code == 200 and service.token.encode() not in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    form["fn_sweep"] = [0.2]
    code, _, body = http(
        service,
        "/api/v1/prepare",
        method="POST",
        body=json.dumps(request(form)),
        headers=authorized(service),
    )
    assert code == 200
    assert json.loads(body)["runs"][0]["execution"] == "not_started"
    code, _, body = http(service, headers=authorized(service))
    assert code == 200
    assert json.loads(body)["runtime"]["supported_runtime_verified"] is False
    # every name given so far, from which the interface proposes the next automatic name
    assert json.loads(body)["case_names"] == [json.loads(body)["runs"][0]["display_name"]]
    assert (
        http(
            service,
            "/api/v1/solve",
            method="POST",
            body="{}",
            headers=authorized(service),
        )[0]
        == 404
    )


@pytest.mark.parametrize(
    "changed,expected",
    [
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Host": "evil.example"}, 403),
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
    ],
)
def test_http_rejects_wrong_identity_or_cross_origin(service, changed, expected):
    headers = {**authorized(service), **changed}
    assert http(service, headers=headers)[0] == expected
    assert (
        http(service, "/api/v1/prepare", method="POST", body="{}", headers=headers)[0]
        == expected
    )


def test_http_needs_origin_token_and_bounded_strict_json(service):
    assert http(service)[0] == 401
    assert http(service, headers={"Authorization": "Bearer é"})[0] == 401
    headers = authorized(service)
    del headers["Origin"]
    assert (
        http(service, "/api/v1/prepare", method="POST", body="{}", headers=headers)[0]
        == 403
    )
    headers = authorized(service)
    for body in ('{"x":NaN}', '{"x":1,"x":2}', '{"x":Infinity}', "null"):
        assert (
            http(service, "/api/v1/prepare", method="POST", body=body, headers=headers)[
                0
            ]
            == 422
        )
    headers["Content-Length"] = str(MAX_BODY + 1)
    assert (
        http(service, "/api/v1/prepare", method="POST", body=b"", headers=headers)[0]
        == 413
    )
    assert http(service, "/../../pyproject.toml", headers=authorized(service))[0] == 404


def test_demo_is_offline_and_has_no_fake_resistance():
    demo = document(demo=True)
    assert "fetch(" not in demo and "XMLHttpRequest" not in demo
    assert "No force samples available yet" in demo
    assert "Preview mesh setup" in demo
    assert "<script src=" not in demo
