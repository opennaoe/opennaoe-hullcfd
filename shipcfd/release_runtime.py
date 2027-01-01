# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Verify a compiled application using one digest of its installed files."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path

MANIFEST = "runtime.json"
SCHEMA = "hullcfd.runtime/2"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def payload_identity(root: Path, *, installed=False):
    files = {}
    identity = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        name = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode) or "\\" in name:
            raise ValueError("Unexpected item in CFD runtime: " + name)
        if installed:
            expected = 0o755 if name == "hullcfd" or name.endswith(".sh") else 0o644
            if stat.S_IMODE(mode) != expected:
                raise ValueError("Runtime file permissions changed: " + name)
        if name == MANIFEST:
            continue
        # NUL cannot occur in a filename, and the binary SHA-256 has a fixed length.
        identity.update(name.encode("utf-8") + b"\0")
        identity.update(bytes.fromhex(digest(path)))
        files[name] = path
    if not {"hullcfd", "requirements-runtime.lock", "LICENSE", "NOTICE"} <= files.keys():
        raise ValueError("Incomplete CFD runtime")
    return identity.hexdigest(), files


def verified_files(root: Path, expected_sha256: str | None = None, *, exact=True, installed=False):
    root = root.resolve(strict=True)
    receipt = root / MANIFEST
    if not stat.S_ISREG(receipt.lstat().st_mode) or receipt.stat().st_size > 1024:
        raise ValueError("Invalid CFD version receipt")
    raw = receipt.read_bytes()
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Runtime receipt digest mismatch")
    data = json.loads(raw)
    if (set(data) != {"schema", "version", "platform", "sha256"}
            or data["schema"] != SCHEMA or data["platform"] != "linux-x86_64-cpython312"
            or not re.fullmatch(r"\d+\.\d+\.\d+", data["version"])):
        raise ValueError("Unrecognized CFD runtime")
    identity, files = payload_identity(root, installed=installed)
    if identity != data["sha256"]:
        raise ValueError("The installed CFD application differs from its version receipt")
    files[MANIFEST] = receipt
    return files
