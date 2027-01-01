# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Transfer disk preflight and conservative removal of unpublished staging."""

from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path

from shipcfd.run_record import RunRecordError

TRANSFER_RESERVE = 256 * 1024 * 1024
MAX_SCAN = 50_000
MAX_REMOVALS = 64
_IDENTITY = re.compile(r"[0-9a-f]{32}\Z")
_STAGING = {
    "uploads": re.compile(r"\.upload-[0-9a-f]{32}\Z"),
    "cluster_returns": re.compile(r"\.receiving-[0-9a-f]{32}\.zip\Z"),
    "executions": re.compile(r"\.(?:import|capturing)-[a-z0-9_]{8}\Z"),
    "cluster_exports": re.compile(r"\.export-[a-z0-9_]{8}\Z"),
}


def private_binary_file(path):
    """Create a new private staging file without changing the process umask.

    Exclusive creation refuses existing files and final-component symlinks.
    Requesting 0600 at creation prevents a group-writable interval under the
    common 002 umask; more restrictive umasks remain respected.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def private_directory_tree(path, *, exist_ok=True):
    """Make missing directories private, leaving existing permissions intact.

    Unlike Path.mkdir(parents=True), every newly created parent uses 0700.
    Existing symlinks/non-directories encountered while creating the path are
    refused; callers still own and verify their storage namespace.
    """
    path = Path(path)
    # abspath removes lexical '..' without following a symlink as resolve does.
    absolute = Path(os.path.abspath(path))
    chain = [*reversed(absolute.parents), absolute]
    missing = []
    for candidate in chain:
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            missing.append(candidate)
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(
                f"Application storage is not a plain directory: {candidate}"
            )
        if candidate == absolute and not exist_ok:
            raise FileExistsError(f"Application storage already exists: {path}")
    for candidate in missing:
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError:
            if candidate == absolute and not exist_ok:
                raise
            if not stat.S_ISDIR(candidate.lstat().st_mode):
                raise NotADirectoryError(
                    f"Application storage is not a plain directory: {candidate}"
                )
    return path


def require_free_space(path, required_bytes):
    """Keep an OS reserve above the expected additional transfer footprint.

    This is a preflight, not a quota: another process can consume disk space
    after this check, so callers must still handle failed writes.
    """
    if type(required_bytes) is not int or required_bytes < 0:
        raise RunRecordError("Invalid transfer disk budget")
    free = shutil.disk_usage(path).free
    required = required_bytes + TRANSFER_RESERVE
    if free < required:
        raise RunRecordError(
            "Not enough free disk space for this transfer: "
            f"{required / 1024**3:.2f} GiB required including a 256 MiB "
            f"reserve; {free / 1024**3:.2f} GiB available. "
            "Free space or choose a smaller file, then retry."
        )


def _directory(path, device):
    try:
        info = path.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and info.st_dev == device
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022
        )
    except OSError:
        return False


def _children(path, device, budget):
    if not _directory(path, device) or budget[0] <= 0:
        return None
    result = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                budget[0] -= 1
                if budget[0] <= 0:
                    # An exhausted enumeration is not proof of a complete tree.
                    return None
                result.append(Path(entry.path))
    except OSError:
        return None
    return result


def _plain_tree(path, device, budget, mounts):
    pending = [path]
    while pending:
        current = pending.pop()
        if current in mounts or budget[0] <= 0:
            return False
        try:
            info = current.lstat()
        except OSError:
            return False
        if info.st_dev != device or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return False
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                return False
        elif stat.S_ISDIR(info.st_mode):
            children = _children(current, device, budget)
            if children is None:
                return False
            pending.extend(children)
        else:
            return False
    return True


def _mount_points():
    """Observe bind mounts too; same-device mounts are invisible to st_dev."""
    try:
        with Path("/proc/self/mountinfo").open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if not raw or len(raw) > 1024 * 1024:
            return None
        points = set()
        for line in raw.decode("utf-8").splitlines():
            fields = line.split()
            if len(fields) < 10 or "-" not in fields[6:]:
                return None
            name = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            if not name.startswith("/"):
                return None
            points.add(Path(name))
        return points
    except (OSError, UnicodeError):
        return None


def cleanup_transfer_staging(workspace):
    """Called only with the GUI writer lock, before accepting any requests.

    Only reserved, unpublished transfer names are candidates. Unknown storage,
    links, special files, different owners and mount crossings are preserved.
    """
    root = Path(workspace)
    device = root.lstat().st_dev
    mounts = _mount_points()
    if mounts is None or not _directory(root, device):
        return 0
    budget = [MAX_SCAN]
    locations = [root / "uploads"]
    for revision in _children(root / "revisions", device, budget) or ():
        if not _IDENTITY.fullmatch(revision.name) or not _directory(revision, device):
            continue
        for run in _children(revision / "runs", device, budget) or ():
            if _IDENTITY.fullmatch(run.name) and _directory(run, device):
                locations.extend(run / name for name in _STAGING if name != "uploads")
    removed = 0
    for parent in locations:
        ancestor = root
        safe_namespace = True
        for part in parent.relative_to(root).parts:
            ancestor = ancestor / part
            if ancestor in mounts or not _directory(ancestor, device):
                safe_namespace = False
                break
        if not safe_namespace:
            continue
        for path in _children(parent, device, budget) or ():
            if removed >= MAX_REMOVALS or budget[0] <= 0:
                return removed
            if not _STAGING[parent.name].fullmatch(path.name):
                continue
            try:
                mode = path.lstat().st_mode
            except OSError:
                continue
            expected_type = (
                stat.S_ISREG if parent.name == "cluster_returns" else stat.S_ISDIR
            )
            if not expected_type(mode) or not _plain_tree(path, device, budget, mounts):
                continue
            try:
                if stat.S_ISDIR(mode):
                    if not shutil.rmtree.avoids_symlink_attacks:
                        continue
                    shutil.rmtree(path)
                else:
                    path.unlink()
                removed += 1
            except OSError:
                # A cleanup failure must not make saved work unavailable.
                continue
    return removed
