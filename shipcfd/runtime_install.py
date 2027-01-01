# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Stage a verified native application version in the managed Linux distribution."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from shipcfd.release_runtime import verified_files


def stage(source: Path, versions: Path, expected_sha256: str) -> Path:
    """Return an intact version. Keep older/damaged versions available for recovery."""
    if not re.fullmatch("[a-f0-9]{64}", expected_sha256):
        raise ValueError("The installer must supply the expected SHA-256 of the runtime manifest")
    source = source.resolve(strict=True)
    versions = Path(os.path.abspath(versions))
    if versions.resolve() != versions or versions.is_relative_to(source) or source.is_relative_to(versions):
        raise ValueError("Choose a separate, unlinked directory for installed versions")
    files = verified_files(source, expected_sha256, exact=True)
    versions.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Directory flock does not create or follow a potentially stale lock file.
    guard = os.open(versions, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
        preferred = versions / expected_sha256
        for candidate in [preferred, *sorted(versions.glob(expected_sha256 + "-repair-*"))]:
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            try:
                verified_files(candidate, expected_sha256, exact=True, installed=True)
                return candidate
            except (OSError, ValueError, KeyError):
                continue
        target = preferred
        if os.path.lexists(target):
            target = versions / (expected_sha256 + "-repair-" + uuid.uuid4().hex)
        temporary = Path(tempfile.mkdtemp(prefix=".pending-", dir=versions))
        try:
            for name, path in files.items():
                dest = temporary / name
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
                dest.chmod(0o755 if name == "hullcfd" or name.endswith(".sh") else 0o644)
            verified_files(temporary, expected_sha256, exact=True, installed=True)
            temporary.rename(target)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return target
    finally:
        os.close(guard)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Stage the verified HullCFD application files.")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--versions", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        print(stage(args.source, args.versions, args.manifest_sha256))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, str(error) + "\n")
