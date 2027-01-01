# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Authenticated saved folders follow the selected immutable case and analysis."""

from __future__ import annotations

import json
import uuid

import pytest

from shipcfd.gui.results import saved_location
from tests.test_gui_results import completed_service  # noqa: F401 (a fixture)
from tests.test_local_gui import authorized, form, http  # noqa: F401 (form is a fixture)

pytest_plugins = ("tests.test_native_runtime",)


@pytest.mark.parametrize("distro", ["Ubuntu-24.04", "Private engine Δ"])
def test_wsl_explorer_path_uses_actual_distribution_and_local_folder(
    tmp_path, monkeypatch, distro
):
    folder = tmp_path / "saved work Δ" / "analyses"
    monkeypatch.setenv("WSL_DISTRO_NAME", distro)
    location = saved_location(folder)
    assert location["path"] == str(folder.resolve())
    assert location["explorer_path"] == "\\\\wsl$\\" + distro + str(
        folder.resolve()
    ).replace("/", "\\")


@pytest.mark.parametrize(
    "distro",
    [
        "",
        "..",
        "../other",
        "bad\\name",
        "bad:name",
        " leading",
        "trailing.",
        "bad\nname",
    ],
)
def test_no_guessed_or_malformed_windows_share(tmp_path, monkeypatch, distro):
    monkeypatch.setenv("WSL_DISTRO_NAME", distro)
    location = saved_location(tmp_path)
    assert location == {"path": str(tmp_path.resolve()), "explorer_path": None}


def test_non_wsl_reports_linux_path_and_unrepresentable_unc_is_not_invented(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    assert saved_location(tmp_path)["explorer_path"] is None
    monkeypatch.setenv("WSL_DISTRO_NAME", "Actual-Distro")
    assert saved_location(tmp_path / "linux:only")["explorer_path"] is None


def test_authenticated_metadata_keeps_earlier_analysis_folder_after_case_update(
    completed_service, monkeypatch
):
    server, source = completed_service
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    code, _, body = http(server, headers=authorized(server))
    state = json.loads(body)
    assert code == 200
    selected = state["analyses"][0]
    analysis_id = selected["analysis_id"]
    case_folder = (server.workspace.path / source["record"]).parent
    analysis_folder = case_folder / "analyses" / analysis_id
    url = f"/api/v1/result?run_id={source['run_id']}&analysis_id={analysis_id}"
    assert http(server, url)[0] == 401
    code, _, body = http(server, url, headers=authorized(server))
    locations = json.loads(body)["saved_locations"]
    assert code == 200
    assert locations == {
        "workspace": saved_location(server.workspace.path),
        "case": saved_location(case_folder),
        "analysis": saved_location(analysis_folder),
    }
    assert selected["saved_location"] == locations["analysis"]
    assert state["saved_locations"]["cases"][source["run_id"]] == locations["case"]
    monkeypatch.setenv("WSL_DISTRO_NAME", "Actual-private-engine")
    code, _, body = http(server, url, headers=authorized(server))
    assert json.loads(body)["saved_locations"]["analysis"]["explorer_path"].startswith(
        "\\\\wsl$\\Actual-private-engine\\"
    )
    updated = server.execution.solver_settings(
        {
            "run_id": source["run_id"],
            "input_sha256": source["input_sha256"],
            "expected_revision": server.workspace.current,
            "request_id": uuid.uuid4().hex,
            "mode": "update_current",
            "end_time": 12,
            "write_interval": 1,
        }
    )["runs"][0]
    _, _, body = http(server, headers=authorized(server))
    new_state = json.loads(body)
    folders = new_state["saved_locations"]["cases"]
    assert folders[source["run_id"]]["path"] == str(case_folder)
    assert folders[updated["run_id"]]["path"] == str(
        (server.workspace.path / updated["record"]).parent
    )
    assert folders[source["run_id"]] != folders[updated["run_id"]]
    code, _, body = http(server, url, headers=authorized(server))
    assert code == 200
    assert json.loads(body)["saved_locations"]["analysis"]["path"] == str(
        analysis_folder
    )
