# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Connect the Quick writer to the workspace using synthetic solver output."""

import csv
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shipcfd import methods
from shipcfd.execution_results import analyse_execution, capture_execution
from shipcfd.gui.projects import ProjectDocuments
from shipcfd.gui.results import ResultsManager
from shipcfd.gui.storage import WorkspaceStorage
from shipcfd.gui.workspace import PreparationWorkspace
from tests.test_local_gui import form, request
from tests.test_quick_estimate_app import _execute


@pytest.mark.parametrize("completed", [True, False])
def test_quick_writer_to_saved_case(tmp_path, completed):
    settings = form.__wrapped__()
    settings.update(
        method=methods.QUICK_ESTIMATE, mesh_preset="fine-fs-coarse", fn_sweep=[0.25]
    )
    root = tmp_path / "project"
    ws = PreparationWorkspace(root)
    try:
        prepared = ws.prepare(request(settings))["runs"][0]
        assert prepared["method"] == methods.QUICK_ESTIMATE
        path = root / prepared["record"]
        seen = {}
        job = _execute(path, root, solve_ok=completed, seen=seen)
        execution = capture_execution(root, job)
        analysis = analyse_execution(path, execution.name, diagnostic=not completed)
    finally:
        ws.close()

    # Recreate the workspace from the on-disk records before looking up the case.
    ws = PreparationWorkspace(root)
    try:
        run = ws.state()["runs"][0]
        assert run["method"] == methods.QUICK_ESTIMATE
        assert run["prepared_hull_sha256"] == prepared["prepared_hull_sha256"]
        queue = {run["run_id"]: job}
        manager = ResultsManager(ws, queue)
        catalogue = manager.catalogue([run])
        if not completed:
            assert not catalogue["analyses"]
            assert "failed" in catalogue["analysis_errors"][run["run_id"]]
            return
        (item,) = catalogue["analyses"]
        ids = run["run_id"], item["analysis_id"]
        view = manager.result(*ids)
        assert view["trace"]["x"] == "iteration"
        q = view["summary"]["quick_estimate"]
        assert q["iteration_start"] == 3001 and q["iteration_end"] == 4000
        assert q["wall"]["face_mean"] == 25
        assert "face mean" in q["wall"]["basis"]
        fingerprint = seen["fingerprint"]["sha256"]
        assert q["mesh"]["fingerprint"]["sha256"] == fingerprint
        assert q["mesh"]["fingerprint"]["domains"] == 2
        assert q["mesh"]["fingerprint"]["files"] == 10
        assert item["R_T"] == pytest.approx(
            4 + sum(q["empirical"][k] for k in ("R_W_N", "R_B_N", "R_TR_N")), rel=1e-4
        )
        assert item["C_T"] == q["total"]["C_T"]
        files = WorkspaceStorage(
            SimpleNamespace(
                workspace=ws,
                results=manager,
                queue=queue,
                projects=ProjectDocuments(ws),
            )
        )
        response = files.save(
            dict(
                stage="results",
                run_id=ids[0],
                input_sha256=run["input_sha256"],
                analysis_id=ids[1],
            )
        )
        assert response["saved"] and "warning" not in response
        directory = Path(response["folder"]["path"])
        for kind, name in (("csv", "results.csv"), ("history", "history.csv")):
            assert (
                (directory / name).read_bytes()
                == manager.download(*ids, kind)[0]
                == (analysis / name).read_bytes()
            )
        with (directory / "results.csv").open() as stream:
            (row,) = csv.DictReader(stream)
        assert row["mesh_sha256"] == fingerprint
        assert float(row["R_T_N"]) == item["R_T"] and float(row["C_T"]) == item["C_T"]
        assert len((directory / "history.csv").read_text().splitlines()) == 4001
        assert (
            json.loads(Path(response["saved_file"]).read_text())["input"]["method"]
            == run["method"]
        )
        # Both reports state the numbers of this analysis, and name the case and its hull file as
        # the project does.
        assert (directory / "report.pdf").read_bytes().startswith(b"%PDF-")
        page = (directory / "report.html").read_text()
        name = ws._metadata[run["run_id"]]["display_name"]
        for text in (f"<h1>{name}</h1>", settings["filename"], ids[1], f"{1e3 * item['C_T']:#.4g}", f"{item['R_T']:#.4g} N"):
            assert text in page, text
    finally:
        ws.close()
