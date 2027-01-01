# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Transfer failures are bounded, publish no partial results, and retain user data."""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import struct
import threading
import time
import zipfile
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from shipcfd.execution_results import capture_execution
from shipcfd.gui.__main__ import Handler
from shipcfd.gui.uploads import copy_stream, filename, save_upload
from shipcfd.gui.workspace import Conflict, PreparationWorkspace, config_from_input
from shipcfd.local_jobs import LocalJobs, StageResult
from shipcfd.run_record import RunRecordError, _sha
from shipcfd.transfer_storage import (
    TRANSFER_RESERVE,
    cleanup_transfer_staging,
    private_binary_file,
    private_directory_tree,
    require_free_space,
)
from tests._synth_post import write_force_dat
from tests.test_local_gui import authorized, http, request

pytest_plugins = ("tests.test_local_gui",)


class UnreadBody:
    def read(self, _size):
        raise AssertionError("body must not be consumed")


@contextmanager
def user_umask(value):
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def assert_receive_released(service):
    # HTTP bytes can reach the client just before the server's finally block.
    acquired = service.receive_lock.acquire(timeout=2)
    if acquired:
        service.receive_lock.release()
    assert acquired, "the finished request retained its receive lock"


def staging(root, kind="uploads", suffix=None):
    parent = root / "uploads"
    if kind != "uploads":
        namespace = "executions" if kind == "capturing" else kind
        parent = root / "revisions" / ("a" * 32) / "runs" / ("b" * 32) / namespace
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if kind == "uploads":
        name = ".upload-" + (suffix or "c" * 32)
    elif kind == "cluster_returns":
        name = ".receiving-" + (suffix or "c" * 32) + ".zip"
    elif kind == "capturing":
        name = ".capturing-" + (suffix or "abcdefgh")
    else:
        name = (".import-" if kind == "executions" else ".export-") + (
            suffix or "abcdefgh"
        )
    path = parent / name
    if kind == "cluster_returns":
        path.write_bytes(b"partial")
    else:
        path.mkdir(mode=0o700)
        (path / "part").write_bytes(b"partial")
    return path


def test_space_budget_preserves_reserve_and_rejects_invalid_budget(
    tmp_path, monkeypatch
):
    free = TRANSFER_RESERVE + 25
    monkeypatch.setattr(
        "shipcfd.transfer_storage.shutil.disk_usage",
        lambda p: SimpleNamespace(free=free),
    )
    require_free_space(tmp_path, 25)
    with pytest.raises(RunRecordError, match="free disk space"):
        require_free_space(tmp_path, 26)
    for budget in (-1, True, 0.5):
        with pytest.raises(RunRecordError, match="budget"):
            require_free_space(tmp_path, budget)


def test_low_space_upload_reads_no_body_or_partial_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "shipcfd.transfer_storage.shutil.disk_usage", lambda p: SimpleNamespace(free=0)
    )
    with pytest.raises(RunRecordError, match="free disk space"):
        save_upload(tmp_path, "hull.obj", UnreadBody(), 100)
    assert not list((tmp_path / "uploads").iterdir())


def test_interrupted_upload_is_private_and_cleanable_under_group_umask(tmp_path):
    with user_umask(0o002):
        pending = tmp_path / "uploads" / (".upload-" + "c" * 32)
        private_directory_tree(pending)
        with pytest.raises(ValueError, match="Incomplete upload"):
            copy_stream(io.BytesIO(b"partial"), pending / "hull", 10, limit=10)
        assert stat.S_IMODE((pending / "hull").stat().st_mode) == 0o600
        assert stat.S_IMODE(pending.parent.stat().st_mode) == 0o700
        published = save_upload(tmp_path, "saved.obj", io.BytesIO(b"saved"), 5)
    assert cleanup_transfer_staging(tmp_path) == 1
    assert not pending.exists()
    assert (tmp_path / "uploads" / published["upload_id"] / "hull").read_bytes() == b"saved"


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-symlink"])
def test_private_file_creation_never_overwrites_existing_paths(tmp_path, kind):
    target, original = tmp_path / "stage", tmp_path / "original"
    original.write_bytes(b"saved user data")
    if kind == "file":
        target.write_bytes(b"existing stage")
    else:
        target.symlink_to(original if kind == "symlink" else tmp_path / "missing")
    with pytest.raises(FileExistsError):
        private_binary_file(target)
    assert original.read_bytes() == b"saved user data"
    if kind == "file":
        assert target.read_bytes() == b"existing stage"
    else:
        assert target.is_symlink()


def test_private_parents_preserve_existing_modes_and_refuse_links(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    existing.chmod(0o770)
    with user_umask(0o002):
        target = private_directory_tree(existing / "new" / "nested")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o770
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    alias = tmp_path / "alias"
    alias.symlink_to(existing, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        private_directory_tree(alias)
    with pytest.raises(NotADirectoryError):
        private_directory_tree(alias / "missing" / "nested")
    assert not (existing / "missing").exists()


@pytest.mark.parametrize(
    "character", ["\x7f", "\x85", "\u202e", "\u200b", "\u2028", "\u2029"]
)
def test_unicode_controls_rejected_for_stream_and_legacy_form(form, character):
    name = "hull" + character + ".obj"
    with pytest.raises(ValueError, match="filename"):
        filename(name)
    form["filename"] = name
    with pytest.raises(ValueError, match="filename"):
        config_from_input(form)


def test_http_low_space_returns_before_receiving_body(service, monkeypatch):
    monkeypatch.setattr(
        "shipcfd.transfer_storage.shutil.disk_usage", lambda p: SimpleNamespace(free=0)
    )
    headers = {
        **authorized(service),
        "Content-Type": "application/octet-stream",
        "Content-Length": "100",
    }
    code, _, body = http(
        service, "/api/v1/hull-upload?filename=hull.obj", method="POST", headers=headers
    )
    assert code == 422 and b"free disk space" in body
    assert_receive_released(service)
    assert not (service.workspace.path / "uploads").exists()


def test_write_failure_returns_error_releases_lock_and_discards_partial(
    service, monkeypatch
):
    def failed_write(_stream, target, _length, **_options):
        target.write_bytes(b"partial")
        raise OSError("disk became full after preflight")

    monkeypatch.setattr("shipcfd.gui.uploads.copy_stream", failed_write)
    headers = {**authorized(service), "Content-Type": "application/octet-stream"}
    code, _, body = http(
        service,
        "/api/v1/hull-upload?filename=hull.obj",
        method="POST",
        headers=headers,
        body=b"abc",
    )
    assert code == 500 and b"saved cases are retained" in body
    assert_receive_released(service)
    assert not list((service.workspace.path / "uploads").iterdir())


def test_one_receive_before_body_and_lock_released_after_disconnect(service):
    first = socket.create_connection(service.server_address, timeout=3)
    first.sendall(
        (
            "POST /api/v1/hull-upload?filename=hull.obj HTTP/1.1\r\n"
            f"Host: {service.authority}\r\nOrigin: {service.origin}\r\n"
            f"Authorization: Bearer {service.token}\r\n"
            "Content-Type: application/octet-stream\r\nContent-Length: 100\r\n\r\n"
        ).encode()
    )
    deadline = time.monotonic() + 3
    while not service.receive_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.receive_lock.locked()
    headers = {
        **authorized(service),
        "Content-Type": "application/octet-stream",
        "Content-Length": "100",
    }
    try:
        code, _, body = http(
            service,
            "/api/v1/hull-upload?filename=other.obj",
            method="POST",
            headers=headers,
        )
        assert code == 409 and b"Another upload" in body
    finally:
        first.close()
    deadline = time.monotonic() + 3
    while service.receive_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert_receive_released(service)
    assert not list((service.workspace.path / "uploads").glob(".upload-*"))
    headers.pop("Content-Length")
    assert (
        http(
            service,
            "/api/v1/hull-upload?filename=other.obj",
            method="POST",
            headers=headers,
            body=b"abc",
        )[0]
        == 200
    )


def test_download_failure_after_headers_never_starts_second_response(tmp_path):
    path = tmp_path / "payload"
    path.write_bytes(b"stored bytes")
    statuses = []

    class BrokenOutput:
        def write(self, _data):
            raise TimeoutError("client stopped reading")

    handler = object.__new__(Handler)
    handler.wfile = BrokenOutput()
    handler.send_response = statuses.append
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    handler.close_connection = False
    handler._download_file(path, "application/octet-stream", "hull.obj")
    assert statuses == [200] and handler.close_connection is True
    with pytest.raises(FileNotFoundError):
        handler._download_file(
            tmp_path / "missing", "application/octet-stream", "hull.obj"
        )
    assert statuses == [200]


def test_published_upload_response_disconnect_is_not_a_second_error(tmp_path):
    handler = object.__new__(Handler)
    handler.server = SimpleNamespace(
        workspace=SimpleNamespace(path=tmp_path),
        receive_lock=threading.Lock(),
        execution=SimpleNamespace(closing=threading.Event()),
    )
    handler.headers = Message()
    handler.headers["Content-Type"] = "application/octet-stream"
    handler.headers["Content-Length"] = "3"
    handler.rfile = io.BytesIO(b"abc")
    handler._parameters = lambda _keys: {"filename": "hull.obj"}
    statuses = []

    def disconnected(status, _body):
        statuses.append(status)
        raise BrokenPipeError("client disconnected")

    handler._send = disconnected
    handler._stream_upload("/api/v1/hull-upload")
    assert statuses == [200]
    assert not handler.server.receive_lock.locked()
    assert len(list((tmp_path / "uploads").glob("*/upload.json"))) == 1


def test_cleanup_removes_only_reserved_unpublished_names(tmp_path):
    paths = [
        staging(tmp_path, k)
        for k in ("uploads", "cluster_returns", "executions", "cluster_exports", "capturing")
    ]
    preserved = []
    for parent in {p.parent for p in paths}:
        for name in ("saved-user-file", "d" * 32, ".import-arbitrary", ".upload-user"):
            p = parent / name
            p.write_bytes(b"preserved")
            preserved.append(p)
    assert cleanup_transfer_staging(tmp_path) == 5
    assert all(not p.exists() for p in paths)
    assert all(p.read_bytes() == b"preserved" for p in preserved)


@pytest.mark.parametrize("namespace", ["uploads", "capturing"])
def test_cleanup_waits_for_workspace_writer_lock(tmp_path, namespace):
    ws = PreparationWorkspace(tmp_path)
    pending = staging(tmp_path, namespace)
    try:
        with pytest.raises(Conflict, match="already open"):
            PreparationWorkspace(tmp_path)
        assert pending.exists()
    finally:
        ws.close()
    ws = PreparationWorkspace(tmp_path)
    try:
        assert not pending.exists()
    finally:
        ws.close()


@pytest.mark.parametrize(
    "kind", ["symlink", "hardlink", "fifo", "writable-file", "writable-directory"]
)
@pytest.mark.parametrize("namespace", ["uploads", "capturing"])
def test_cleanup_preserves_uncertain_trees(tmp_path, kind, namespace):
    pending = staging(tmp_path, namespace)
    outside = tmp_path / "user-file"
    outside.write_bytes(b"user bytes")
    member = pending / "part"
    if kind == "symlink":
        member.unlink()
        member.symlink_to(outside)
    elif kind == "hardlink":
        member.unlink()
        os.link(outside, member)
    elif kind == "fifo":
        member.unlink()
        os.mkfifo(member)
    elif kind == "writable-file":
        member.chmod(0o666)
    else:
        pending.chmod(0o777)
    assert cleanup_transfer_staging(tmp_path) == 0
    assert pending.exists() and outside.read_bytes() == b"user bytes"


@pytest.mark.parametrize(
    "mount_target", ["root-of-staging", "nested", "namespace", "unknown"]
)
@pytest.mark.parametrize("namespace", ["uploads", "capturing"])
def test_cleanup_preserves_mounts_and_unknown_mount_state(
    tmp_path, monkeypatch, mount_target, namespace
):
    pending = staging(tmp_path, namespace)
    mounted = {
        "root-of-staging": pending,
        "nested": pending / "part",
        "namespace": pending.parent,
    }
    monkeypatch.setattr(
        "shipcfd.transfer_storage._mount_points",
        lambda: None if mount_target == "unknown" else {mounted[mount_target]},
    )
    assert cleanup_transfer_staging(tmp_path) == 0
    assert pending.exists()


def test_cleanup_preserves_foreign_owner_and_exact_scan_exhaustion(
    tmp_path, monkeypatch
):
    pending = staging(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(
            "shipcfd.transfer_storage.os.geteuid", lambda: pending.stat().st_uid + 1
        )
        assert cleanup_transfer_staging(tmp_path) == 0
    monkeypatch.setattr("shipcfd.transfer_storage.MAX_SCAN", 2)
    assert cleanup_transfer_staging(tmp_path) == 0 and pending.exists()


def test_cleanup_preserves_foreign_owned_capture_member(tmp_path, monkeypatch):
    pending = staging(tmp_path, "capturing")
    member = pending / "part"
    original = Path.lstat

    def foreign_owner(path):
        result = original(path)
        if path == member:
            fields = list(result)
            fields[4] = result.st_uid + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "lstat", foreign_owner)
    assert cleanup_transfer_staging(tmp_path) == 0
    assert member.read_bytes() == b"partial"


def test_interrupted_capture_under_group_umask_is_cleaned_only_on_restart(
    tmp_path, form, monkeypatch
):
    form["fn_sweep"] = [0.2]
    form["mesh_preset"] = "fine-fs-coarse"

    def runner(context, cancel):
        (context.case_dir / "log.fixture").write_text("SYNTHETIC TEST\nEnd\n")
        if context.phase == "solve":
            write_force_dat(context.case_dir, np.linspace(0.01, 10, 11), np.full(11, -50.0))
        return StageResult(0, True, mesh_checks_passed=True, normal_end_reached=True)

    class AbruptExit(BaseException):
        pass

    def interrupted_marker(path, data):
        raise AbruptExit("simulated process loss before publication")

    with user_umask(0o002):
        ws = PreparationWorkspace(tmp_path)
        try:
            run = ws.prepare(request(form))["runs"][0]
            record = tmp_path / run["record"]
            with LocalJobs(tmp_path, runner, runner_identity="synthetic/staging") as queue:
                queue.submit(record, expected_sha256=_sha(record), key="capture", until="solve")
                queue.run_next()
                state = queue.run_next()
            monkeypatch.setattr("shipcfd.execution_results.marker", interrupted_marker)
            with pytest.raises(AbruptExit):
                capture_execution(tmp_path, state)
            pending = next((record.parent / "executions").glob(".capturing-*"))
            assert all(not p.stat().st_mode & 0o022 for p in pending.rglob("*"))
            source = tmp_path / state["active_attempt"] / "case/log.fixture"
            saved = pending / "outputs/log.fixture"
            assert saved.read_bytes() == source.read_bytes()
            assert saved.stat().st_mtime_ns == source.stat().st_mtime_ns
            with pytest.raises(Conflict, match="already open"):
                PreparationWorkspace(tmp_path)
            assert pending.exists()
        finally:
            ws.close()
    reopened = PreparationWorkspace(tmp_path)
    try:
        assert not pending.exists()
        assert source.read_text() == "SYNTHETIC TEST\nEnd\n"
        assert reopened.state()["runs"][0]["run_id"] == run["run_id"]
    finally:
        reopened.close()


def test_cleanup_caps_removal_count(tmp_path):
    pending = [staging(tmp_path, suffix=f"{i:032x}") for i in range(65)]
    assert cleanup_transfer_staging(tmp_path) == 64
    assert sum(p.exists() for p in pending) == 1


def test_dot_execution_and_analysis_are_hidden(service, form):
    form["fn_sweep"] = [0.2]
    run = service.workspace.prepare(request(form))["runs"][0]
    root = (service.workspace.path / run["record"]).parent
    for directory, marker in (
        ("executions/.import-abcdefgh", "execution.json"),
        ("analyses/.partial", "analysis.json"),
    ):
        path = root / directory
        path.mkdir(parents=True)
        (path / marker).write_text("not published JSON")
    catalogue = service.execution.results.catalogue([run])
    assert catalogue["executions"] == catalogue["analyses"] == []


def test_real_corrupt_deflate_returns_json_without_partial_import(service, form):
    form["fn_sweep"] = [0.2]
    run = service.workspace.prepare(request(form))["runs"][0]
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("cluster-export.json", b"{}" * 128)
        archive.writestr("cluster-return.json", b"{}")
        archive.writestr("cluster-inputs.json", b"{}")
    raw = bytearray(stream.getvalue())
    name_length, extra_length = struct.unpack_from("<HH", raw, 26)
    start = 30 + name_length + extra_length
    raw[start] = 0x07  # BFINAL=1, reserved DEFLATE block type=3.
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        import zlib

        with pytest.raises(zlib.error):
            archive.read("cluster-export.json")
    headers = {**authorized(service), "Content-Type": "application/octet-stream"}
    code, _, body = http(
        service,
        "/api/v1/cluster-import?run_id=" + run["run_id"],
        method="POST",
        body=bytes(raw),
        headers=headers,
    )
    assert code == 422 and "ZIP" in json.loads(body)["error"]
    assert_receive_released(service)
    root = (service.workspace.path / run["record"]).parent
    assert not list((root / "executions").iterdir())
    assert not list((root / "cluster_returns").iterdir())
