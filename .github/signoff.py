# SPDX-FileCopyrightText: 2027 OpenNAOE
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check sign-off trailers without printing contributor names or email addresses."""

import re
import subprocess
import sys


def git(*args, data=None):
    return subprocess.run(["git", *args], check=True, input=data, stdout=subprocess.PIPE).stdout


def check(base, head):
    if not all(re.fullmatch("[0-9a-f]{40}", value) for value in (base, head)):
        raise ValueError("Expected two full commit IDs")
    # GitHub's Update branch creates a merge commit without a contributor trailer.
    commits = git("rev-list", "--no-merges", base + ".." + head).splitlines()
    if not commits:
        raise ValueError("No new commits to check")
    for revision in commits:
        message = git("show", "-s", "--format=%B", revision)
        trailers = git("interpret-trailers", "--parse", data=message)
        if not re.search(
            rb"(?im)^Signed-off-by:[ \t]+[^<>\r\n]*[^<>\s][ \t]+<[^<>\s@]+@[^<>\s@]+>[ \t]*$", trailers
        ):
            raise ValueError(f"Missing sign-off at {revision[:10].decode()}. See CONTRIBUTING.md.")
    print(len(commits), "commit sign-offs checked")


if __name__ == "__main__":
    check(*sys.argv[1:])
