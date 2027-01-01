# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Delete only a reviewed logical case's owned run trees and browsing folder.

Preparation-chain metadata and shared source geometry stay intact. A durable
catalogue tombstone precedes deletion so interrupted cleanup can be retried.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat

from shipcfd.gui.workspace import Conflict


def deletion_paths(workspace, case_id, *, view_ids=None):
    versions = workspace._case_versions[case_id]
    paths = []
    for run in workspace.runs:
        if run["run_id"] not in versions:
            continue
        relative = f"revisions/{workspace._metadata[run['run_id']]['revision']}/runs/{run['run_id']}/input.json"
        if run["record"] != relative:
            raise Conflict(
                "Case storage identity is inconsistent; no files were deleted"
            )
        paths.append(workspace.path / relative.rsplit("/", 1)[0])
    name = workspace._metadata[case_id]["display_name"]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.+-]{0,100}", name):
        raise Conflict("Case folder identity is invalid; no files were deleted")
    paths.append(workspace.path / "cases" / name)
    paths.extend(
        workspace.path / "views" / v
        for v in (
            workspace._purge_views.get(case_id, []) if view_ids is None else view_ids
        )
    )
    return paths


def case_views(workspace, versions):
    views = workspace.path / "views"
    if views.is_symlink():
        raise Conflict("Linked display cache was retained; it cannot be deleted safely")
    found = []
    for folder in views.glob("*"):
        if (
            folder.is_symlink()
            or not folder.is_dir()
            or not re.fullmatch(r"[0-9a-f]{32}", folder.name)
        ):
            continue
        marker = folder / "request.json"
        if not marker.exists():
            marker = folder / "display.json"  # Earlier successful display builds.
        if (
            marker.is_symlink()
            or not marker.is_file()
            or marker.stat().st_size > 256 * 1024 * 1024
        ):
            continue
        try:
            value = json.loads(marker.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("run_id") in versions:
            found.append(folder.name)
    return sorted(found)


def validate_paths(workspace, case_id, *, view_ids=None):
    paths = deletion_paths(workspace, case_id, view_ids=view_ids)
    for path in paths:
        for item in (*reversed(path.parents), path):
            if not item.is_relative_to(workspace.path):
                continue
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise Conflict(
                    "Linked or unexpected case storage was retained; no deletion will follow it"
                )
        if not path.exists():
            continue
        if path.parent.name == "cases":
            marker = path / ".hullcfd-folder.json"
            if (
                marker.is_symlink()
                or not marker.is_file()
                or marker.stat().st_size > 262144
            ):
                raise Conflict(
                    "Browsing folder ownership is uncertain; it was retained"
                )
            data = json.loads(marker.read_text())
            owner = data.get("owner", {})
            if (
                owner.get("schema") != "shipcfd.logical-case-folder/1"
                or owner.get("case_id") != case_id
            ):
                raise Conflict(
                    "Browsing folder belongs to another case; it was retained"
                )
        # rmtree never follows interior symlinks. Reject nested mount points;
        # a mounted disk is not exclusively owned case storage.
        for directory, children, _ in os.walk(path, followlinks=False):
            if os.path.ismount(directory):
                raise Conflict(
                    "Mounted case storage was retained; unmount it before deleting"
                )
            children[:] = [
                c for c in children if not (path.__class__(directory) / c).is_symlink()
            ]
    if not shutil.rmtree.avoids_symlink_attacks:
        raise Conflict("This platform cannot safely delete case folders")
    return paths


def dependent_jobs(workspace, states, versions):
    prefixes = [
        str(p.relative_to(workspace.path)) + "/"
        for p in deletion_paths(workspace, workspace._run_cases[versions[0]])
        if p.is_relative_to(workspace.revisions)
    ]

    def references(value):
        if isinstance(value, str):
            return any(value.startswith(p) for p in prefixes)
        if isinstance(value, dict):
            return any(references(v) for v in value.values())
        if isinstance(value, (tuple, list)):
            return any(references(v) for v in value)
        return False

    return [
        s["job_id"]
        for s in states
        if s["job_id"] not in versions
        and s["job_id"] not in workspace._tombstones
        and references(s)
    ]


def remove_paths(paths, *, root):
    # Bind every parent through directory descriptors. A swapped ancestor
    # symlink must never redirect rmtree outside the reviewed workspace.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    for path in paths:
        parent = os.open(root, flags)
        try:
            parts = path.relative_to(root).parts
            try:
                for part in parts[:-1]:
                    next_parent = os.open(part, flags, dir_fd=parent)
                    os.close(parent)
                    parent = next_parent
                shutil.rmtree(parts[-1], dir_fd=parent)
            except FileNotFoundError:
                continue  # Previously completed cleanup is idempotent.
        finally:
            os.close(parent)
    # Exported copies outside these owned folders are deliberately untouched.
