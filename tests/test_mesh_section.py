# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Analytic face cuts and native encodings, independent of CFD solutions."""
import json
import subprocess
import threading
from pathlib import Path

import numpy as np
import pytest

from shipcfd.gui.mesh_section import _cut_face, read_waterplane_mesh
from shipcfd.gui.workspace import InputError
from tests.test_native_mesh_surface import FACES, POINTS, mesh


@pytest.mark.parametrize("kwargs", [{}, {"binary": False}, {"endian": ">"}, {"labels": 64, "scalars": 32}, {"compressed": True}, {"face_list": True}])
def test_waterplane_intersects_actual_saved_faces_without_mutation(tmp_path, kwargs):
    mesh(tmp_path, **kwargs)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    data = read_waterplane_mesh(tmp_path, {"processor_count": 0})
    points = np.asarray(data["points"]).reshape(-1, 3)
    assert np.all(points[:, 2] == 0)
    # Triangle 0,1,4 crosses at z=0 two thirds up from the lower vertices.
    expected = [[1/3, -1/3, 0], [2/3, -1/3, 0]]
    assert any(np.allclose(points[s], expected) or np.allclose(points[s], expected[::-1]) for s in data["segments"])
    assert any(np.allclose(points[s], [POINTS[2], POINTS[3]]) or np.allclose(points[s], [POINTS[3], POINTS[2]]) for s in data["segments"])
    assert data["faces"] == [] and data["section_edges"] >= 3
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_plane_aligned_polygon_keeps_only_real_perimeter():
    vertices = np.array([[0,0,0], [2,0,0], [2,1,0], [0,1,0]])
    edges = _cut_face(vertices, 1e-10)
    assert len(edges) == 4
    assert all(np.linalg.norm(a-b) in (1,2) for a,b in edges)


def test_concave_face_cut_keeps_two_disjoint_intervals():
    # U-shaped face in x/z; the plane crosses both arms, not the gap.
    vertices = np.array([[0,0,-1], [3,0,-1], [3,0,1], [2,0,1], [2,0,-.5], [1,0,-.5], [1,0,1], [0,0,1]])
    edges = _cut_face(vertices, 1e-10)
    assert [[a[0], b[0]] for a,b in edges] == [[0.,1.], [2.,3.]]


def test_parallel_duplicates_and_root_background_are_not_added(tmp_path):
    for i in range(2):
        mesh(tmp_path / f"processor{i}")
    one = read_waterplane_mesh(tmp_path / "processor0", {"processor_count": 0})
    # A corrupt serial background must be ignored for decomposed final meshes.
    (tmp_path / "constant/polyMesh").mkdir(parents=True)
    (tmp_path / "constant/polyMesh/faces").write_text("unrelated background")
    both = read_waterplane_mesh(tmp_path, {"processor_count": 2})
    assert both == one


def test_clip_budget_cancel_and_corruption_are_explicit(tmp_path):
    root = mesh(tmp_path)
    clipped = read_waterplane_mesh(tmp_path, {"processor_count": 0}, bounds=[[.4,-.8],[.6,-.1]])
    points = np.array(clipped["points"]).reshape(-1,3)
    assert np.all((points[:,0] >= .4) & (points[:,0] <= .6))
    with pytest.raises(InputError, match="edge budget"):
        read_waterplane_mesh(tmp_path, {"processor_count":0}, max_segments=1)
    cancel = threading.Event(); cancel.set()
    with pytest.raises(InputError, match="cancelled"):
        read_waterplane_mesh(tmp_path, {"processor_count":0}, cancel=cancel)
    (root / "faces").write_bytes((root / "faces").read_bytes()[:-8])
    with pytest.raises(InputError, match="Truncated|expected|Expected|inconsistent"):
        read_waterplane_mesh(tmp_path, {"processor_count":0})


def test_saved_section_edges_render_in_hardware_and_software_without_fake_faces(tmp_path):
    mesh(tmp_path)
    water = {**read_waterplane_mesh(tmp_path,{"processor_count":0}),"kind":"mesh","field":"mesh"}
    hull = {"kind":"mesh","field":"mesh","points":np.array(POINTS).reshape(-1).tolist(),"faces":FACES,"values":None}
    script = """global.window={};require('./shipcfd/gui/static/view3d.js');
const m=window.shipCFD3DMath,data=JSON.parse(process.argv[1]);
console.log(JSON.stringify([null,m.softwareLimits].map(limits=>{
 const scene=m.displayBuffers({kind:'scene',layers:[{role:'hull',data:data.hull},{role:'water',data:data.water}]},limits,true);
 return {edges:scene.section_edges,faces:scene.rendered_faces,linePolygons:scene.polygons.filter(p=>p.points.length===2).length,finite:scene.polygons.every(p=>p.points.flat().every(Number.isFinite))};})));"""
    result = json.loads(subprocess.check_output(["node","-e",script,json.dumps({"hull":hull,"water":water})], cwd=Path(__file__).resolve().parents[1], text=True))
    for item in result:
        assert item == {"edges":2*water["section_edges"],"faces":2*len(FACES),"linePolygons":2*water["section_edges"],"finite":True}


def test_viewer_catalogue_and_conversion_use_frozen_native_volume_faces(workspace, form):
    import uuid
    from types import SimpleNamespace

    from shipcfd.gui.viewer import ViewerManager
    from shipcfd.local_jobs import LocalJobs, StageResult
    from tests.test_local_gui import request
    from tests.test_native_runtime import eventually

    form = {**form, "mesh_preset":"fine-fs-coarse", "fn_sweep":[.2181]}
    run = workspace.prepare(request(form))["runs"][0]
    def runner(context, cancel):
        mesh(context.case_dir)
        return StageResult(0,True,mesh_checks_passed=True,detail="Constructed native mesh fixture")
    queue = LocalJobs(workspace.path, runner, runner_identity="synthetic-waterplane")
    viewer = ViewerManager(workspace, queue, SimpleNamespace(info={"preflight_passed":False}))
    try:
        queue.submit(workspace.path / run["record"], expected_sha256=run["input_sha256"], key=uuid.uuid4().hex)
        queue.run_next()
        catalogue = viewer.catalogue(run["run_id"])["sources"][0]
        assert "waterplane" in [p["name"] for p in catalogue["patches"]]
        selection = {"run_id":run["run_id"],"input_sha256":run["input_sha256"],"attempt":catalogue["attempt"],"kind":"mesh","time":"0","field":"mesh","patch":"waterplane"}
        view = viewer.start(selection)
        eventually(lambda:viewer.status(view["view_id"])["status"]!="loading")
        status = viewer.status(view["view_id"])
        assert status["status"]=="ready", status
        data = viewer.status(view["view_id"],data=True)
        assert data["section_edges"] > 1 and data["faces"]==[]
        assert data["section_bounds"] is not None
        queue._verify_mesh(queue.get(run["run_id"]))
    finally:
        viewer.close();queue.close()


pytest_plugins = ("tests.test_local_gui",)


def test_coordinate_change_during_face_read_rejects_mixed_snapshot(tmp_path, monkeypatch):
    import shipcfd.gui.mesh_section as section
    root = mesh(tmp_path)
    original = section._face_batches
    def changed(*args):
        (root / "points").write_bytes((root / "points").read_bytes() + b"\n")
        yield from original(*args)
    monkeypatch.setattr(section,"_face_batches",changed)
    with pytest.raises(InputError,match="changed"):
        read_waterplane_mesh(tmp_path,{"processor_count":0})
