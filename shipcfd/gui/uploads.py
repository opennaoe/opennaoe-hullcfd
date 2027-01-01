# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Bounded, atomic hull uploads retained for saved project references."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import unicodedata
import uuid
from pathlib import Path

from shipcfd.run_record import _atomic_write, _json_bytes, _sha
from shipcfd.transfer_storage import private_binary_file, require_free_space

MAX_HULL_UPLOAD = 64 * 1024 * 1024
STREAM_CHUNK = 64 * 1024
UPLOAD_SCHEMA = "shipcfd.hull-upload/1"


def identifier(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError("Invalid saved upload identity")
    return value


def filename(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 200
        or any(
            unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} or c in '/\\:"'
            for c in value
        )
        or value in {".", ".."}
        or Path(value).suffix.lower() not in {".obj", ".stl"}
    ):
        raise ValueError("Choose an OBJ or STL file with a plain filename")
    return value


def private_directory(path):
    """Create only our directory; refuse linked or non-directory storage."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Linked application storage is unsupported")
    path.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("Application storage must be a directory")
    return path


def copy_stream(stream, target, length, *, limit, cancelled=lambda: False):
    """Read at most 64 KiB at a time and publish no partial request body."""
    if type(length) is not int or not 0 < length <= limit:
        raise ValueError("Upload exceeds its allowed size")
    digest = hashlib.sha256()
    remaining = length
    with private_binary_file(target) as outgoing:
        while remaining:
            if cancelled():
                raise ValueError("Application is closing; upload was not saved")
            block = stream.read(min(STREAM_CHUNK, remaining))
            if not block:
                raise ValueError("Incomplete upload; choose the file again")
            if len(block) > remaining:
                raise ValueError("Invalid upload stream")
            outgoing.write(block)
            digest.update(block)
            remaining -= len(block)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    return digest.hexdigest()


def save_upload(workspace_path, name, stream, length, *, cancelled=lambda: False):
    name = filename(name)
    root = private_directory(Path(workspace_path) / "uploads")
    require_free_space(root, length)
    upload_id = uuid.uuid4().hex
    pending = root / (".upload-" + upload_id)
    pending.mkdir(mode=0o700)
    try:
        digest = copy_stream(
            stream,
            pending / "hull",
            length,
            limit=MAX_HULL_UPLOAD,
            cancelled=cancelled,
        )
        result = {
            "upload_id": upload_id,
            "filename": name,
            "size": length,
            "sha256": digest,
        }
        _atomic_write(
            pending / "upload.json", _json_bytes({"schema": UPLOAD_SCHEMA, **result})
        )
        os.rename(pending, root / upload_id)
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return result
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def upload_info(workspace_path, upload_id):
    root = Path(workspace_path) / "uploads"
    path = root / identifier(upload_id)
    if root.is_symlink() or path.is_symlink():
        raise ValueError("Linked upload storage is unsupported")
    metadata, hull = path / "upload.json", path / "hull"
    for file in (metadata, hull):
        if file.is_symlink() or not file.is_file():
            raise ValueError("Saved hull upload is unavailable; choose the file again")
    if metadata.stat().st_size > 4096:
        raise ValueError("Invalid saved hull metadata")
    data = json.loads(metadata.read_text())
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "upload_id", "filename", "size", "sha256"}
        or data["schema"] != UPLOAD_SCHEMA
        or data["upload_id"] != upload_id
        or type(data["size"]) is not int
        or not 0 < data["size"] <= MAX_HULL_UPLOAD
        or data["size"] != hull.stat().st_size
        or not isinstance(data["sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", data["sha256"])
        or data["sha256"] != _sha(hull)
    ):
        raise ValueError("Saved hull upload changed; choose the original file again")
    filename(data["filename"])
    return {k: v for k, v in data.items() if k != "schema"}


def resolve_upload(workspace_path, upload_id, name):
    data = upload_info(workspace_path, upload_id)
    if filename(name) != data["filename"]:
        raise ValueError("Saved hull filename does not match its upload")
    return Path(workspace_path) / "uploads" / upload_id / "hull"
