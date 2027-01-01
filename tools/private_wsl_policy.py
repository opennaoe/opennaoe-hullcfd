# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Configure only the ownership-verified Hull Resistance CFD distro; never restart WSL."""

from __future__ import annotations

import argparse
import configparser
import hashlib
import io
import json
import os
import re
import stat
import uuid
from pathlib import Path

POLICY = {
    # Ubuntu's WSL image enables systemd. The engine needs no service, and
    # starting them makes each cold start longer.
    "boot": {"systemd": "false"},
    "user": {"default": "opennaoe"},
    "interop": {"enabled": "false", "appendWindowsPath": "false"},
    "automount": {
        "enabled": "true", "root": "/mnt/", "options": "ro", "mountFsTab": "false",
    },
}


def parse_policy(text):
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    parser.read_string(text)
    # ConfigParser's inherited DEFAULT values are not WSL configuration, and
    # case-colliding directives have ambiguous interpretation by INI readers.
    # Refuse these before rewriting or claiming that a policy is configured.
    if parser.defaults():
        raise ValueError("Unsupported DEFAULT inheritance in private WSL configuration")
    sections = set()
    for section in parser.sections():
        folded = section.casefold()
        if folded in sections or (folded in POLICY and section != folded):
            raise ValueError("Ambiguous section case in private WSL configuration")
        sections.add(folded)
        keys = set()
        for key in parser[section]:
            folded_key = key.casefold()
            if folded_key in keys:
                raise ValueError("Ambiguous key case in private WSL configuration")
            keys.add(folded_key)
    return parser


def policy_matches(parser):
    return all(
        {key.lower(): value for key, value in parser.items(section)}.get(key.lower(), "").strip().lower() == value.lower()
        for section, entries in POLICY.items()
        for key, value in entries.items()
        if parser.has_section(section)
    ) and all(parser.has_section(section) for section in POLICY)


def _bounded_text(path, limit=1024 * 1024):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Live integration readback exceeded its inspection limit")
    return raw.decode("utf-8")


def _unescape_mount(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def _host_filesystem(kind, source, options):
    # Treat additional host/network shares conservatively. Their Windows origin
    # cannot be disproved merely because the filesystem is not named drvfs.
    return (
        kind.lower() in {"drvfs", "9p", "virtiofs", "fuse.virtiofs", "cifs", "smb3"}
        or bool(re.match(r"^[A-Za-z]:", source))
        or "aname=drvfs" in options
    )


def _mount_readback(root):
    mounts = {}
    for line in _bounded_text(root / "proc/mounts").splitlines():
        parts = line.split()
        if len(parts) != 6:
            raise ValueError("Incomplete mount table")
        source, target, kind, options = parts[:4]
        target = _unescape_mount(target)
        if target in mounts:
            raise ValueError("Ambiguous overmounted path")
        mounts[target] = (kind, _unescape_mount(source), options)
    records = []
    seen = set()
    for line in _bounded_text(root / "proc/self/mountinfo").splitlines():
        before, separator, after = line.partition(" - ")
        fields, tail = before.split(), after.split()
        if not separator or len(fields) < 6 or len(tail) != 3 or not re.fullmatch(r"[0-9]+:[0-9]+", fields[2]):
            raise ValueError("Incomplete mount identity table")
        target = _unescape_mount(fields[4])
        if target in seen:
            raise ValueError("Ambiguous overmounted identity")
        seen.add(target)
        records.append({
            "device": fields[2], "root": _unescape_mount(fields[3]),
            "path": target, "kind": tail[0], "source": _unescape_mount(tail[1]),
            "options": fields[5], "super_options": tail[2],
        })
    if not records or not mounts:
        raise ValueError("Mount readback is empty")
    # Same-device aliases may retain a different root and mount-level rw flag.
    host_devices = {r["device"] for r in records
                    if _host_filesystem(r["kind"], r["source"], r["super_options"])}
    selected = [r for r in records if r["device"] in host_devices]
    direct_paths = {p for p, (kind, source, opts) in mounts.items()
                    if _host_filesystem(kind, source, opts)}
    if not direct_paths.issubset({r["path"] for r in selected}):
        raise ValueError("Mount identity readback differs from current mounts")
    windows = []
    for record in selected:
        current = mounts.get(record["path"])
        if current is None or current[0] != record["kind"]:
            raise ValueError("Host mount readback is incomplete")
        mount_ro = "ro" in record["options"].split(",") or "ro" in record["super_options"].split(",")
        table_ro = "ro" in current[2].split(",")
        if mount_ro != table_ro:
            raise ValueError("Mount permissions changed during inspection")
        windows.append({"path": record["path"], "device": record["device"],
                        "root": record["root"], "kind": record["kind"], "read_only": mount_ro})
    binfmt = any(r["kind"] == "binfmt_misc" and r["path"] == "/proc/sys/fs/binfmt_misc" for r in records)
    if binfmt != (mounts.get("/proc/sys/fs/binfmt_misc", (None,))[0] == "binfmt_misc"):
        raise ValueError("Binfmt mount readback differs")
    return windows, binfmt


def _interop_readback(root, environment):
    paths = []
    unix = _bounded_text(root / "proc/net/unix").splitlines()
    if not unix or not unix[0].startswith("Num"):
        raise ValueError("Unix socket readback is unavailable")
    for line in unix[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) < 7:
            raise ValueError("Unix socket readback is incomplete")
        if len(fields) == 8 and ("_interop" in fields[7].lower() or "/run/WSL/" in fields[7]):
            paths.append(fields[7])
    directory = root / "run/WSL"
    if directory.is_symlink():
        raise ValueError("WSL interop directory is linked")
    if directory.exists():
        if not directory.is_dir():
            raise ValueError("WSL interop path is not a directory")
        pending = [directory]
        budget = 10000
        while pending:
            current = pending.pop()
            with os.scandir(current) as children:
                for child in children:
                    budget -= 1
                    if budget < 0:
                        raise ValueError("Interop socket inspection exceeded its limit")
                    path = Path(child.path)
                    info = path.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        raise ValueError("Linked WSL interop entry")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif stat.S_ISSOCK(info.st_mode) or "_interop" in path.name.lower():
                        paths.append("/" + path.relative_to(root).as_posix())
    return sorted(set(paths)), bool(environment.get("WSL_INTEROP"))


def active_policy(root=Path("/"), *, environment=None):
    """Read current integration settings; this is not a security sandbox.

    WSL2 binfmt handlers are VM-global. An enabled handler can therefore leave
    this distro's readback unverified without establishing which distro enabled it.
    """
    root = Path(root)
    environment = os.environ if environment is None else environment
    result = {"active": False, "interop_disabled": False, "windows_mounts": [],
              "mounts_read": False, "binfmt_mounted": False, "windows_handlers": [],
              "sockets_read": False, "interop_sockets": [],
              "interop_environment_present": bool(environment.get("WSL_INTEROP"))}
    try:
        windows, mounted = _mount_readback(root)
        result.update(windows_mounts=windows, mounts_read=True, binfmt_mounted=mounted)
        sockets, env_present = _interop_readback(root, environment)
        result.update(sockets_read=True, interop_sockets=sockets,
                      interop_environment_present=env_present)
        if not mounted:
            return result
        binfmt = root / "proc/sys/fs/binfmt_misc"
        status = _bounded_text(binfmt / "status", 65536).strip()
        handlers = []
        for entry in binfmt.iterdir():
            if entry.name in {"status", "register"}:
                continue
            if entry.is_symlink():
                raise ValueError("Linked binfmt entry")
            text = _bounded_text(entry, 65536)
            if (entry.name.lower().startswith("wslinterop") or
                re.search(r"(?m)^interpreter /init(?:\s|$)", text) or
                re.search(r"(?im)^magic 4d5a", text)):
                state = text.splitlines()[0:1]
                handlers.append({"name": entry.name, "state": state[0] if state else "unknown"})
        result["windows_handlers"] = handlers
        binfmt_disabled = status == "disabled" or (
            status == "enabled" and all(x["state"] == "disabled" for x in handlers)
        )
        result["interop_disabled"] = binfmt_disabled and not sockets and not env_present
        result["active"] = result["interop_disabled"] and bool(windows) and all(x["read_only"] for x in windows)
    except (OSError, UnicodeError, ValueError) as exc:
        result["readback_detail"] = str(exc)
    return result


def read_plain(directory_fd, name, *, required=False):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    except FileNotFoundError:
        if required:
            raise
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0 or info.st_size > 65536:
            raise ValueError(f"Expected a small, root-owned, plain {name}; existing file retained")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(65537)
    finally:
        os.close(fd)


def configure(expected_id, *, root=Path("/")):
    if not re.fullmatch(r"[a-f0-9]{32}", expected_id):
        raise ValueError("Invalid private environment identity")
    root = Path(root)
    etc = os.open(root / "etc", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = "wsl.conf.opennaoe-" + uuid.uuid4().hex
    try:
        marker = read_plain(etc, "opennaoe-environment-id", required=True)
        if marker.decode("ascii").strip() != expected_id:
            raise ValueError("Private environment identity differs; configuration was not changed")
        before = read_plain(etc, "wsl.conf")
        parser = parse_policy((before or b"").decode("utf-8"))
        if not policy_matches(parser):
            if before is not None:
                backup = "wsl.conf.before-opennaoe-" + hashlib.sha256(before).hexdigest()
                try:
                    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=etc)
                except FileExistsError:
                    if read_plain(etc, backup, required=True) != before:
                        raise ValueError("Previous WSL configuration backup differs; no replacement made")
                else:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(before)
                        stream.flush()
                        os.fsync(stream.fileno())
            for section, entries in POLICY.items():
                if not parser.has_section(section):
                    parser.add_section(section)
                for key, value in entries.items():
                    for old_key in list(parser[section]):
                        if old_key.lower() == key.lower():
                            parser.remove_option(section, old_key)
                    parser.set(section, key, value)
            buffer = io.StringIO()
            parser.write(buffer)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=etc)
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write("# Hull Resistance CFD private distro policy; applied by WSL at its next start.\n")
                stream.write(buffer.getvalue())
                stream.flush()
                os.fsync(stream.fileno())
            # Refuse a changed destination rather than replacing uncertain data.
            if read_plain(etc, "wsl.conf") != before:
                raise ValueError("WSL configuration changed while preparing policy; no replacement made")
            os.replace(temporary, "wsl.conf", src_dir_fd=etc, dst_dir_fd=etc)
            os.fsync(etc)
        actual = read_plain(etc, "wsl.conf", required=True)
        if not policy_matches(parse_policy(actual.decode("utf-8"))):
            raise ValueError("WSL policy read-back failed")
    finally:
        try:
            os.unlink(temporary, dir_fd=etc)
        except FileNotFoundError:
            pass
        os.close(etc)
    return inspect(root=root)


def inspect(*, root=Path("/")):
    path = Path(root) / "etc/wsl.conf"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError("Private WSL policy is missing or is not a plain configuration file")
    configured = policy_matches(parse_policy(path.read_text()))
    live = active_policy(root)
    active = configured and live["active"]
    return {
        "schema": "shipcfd.private-wsl-policy/1", "configured": configured,
        "active": active, "activation_pending": not active, "live": live,
        "detail": (
            "Private WSL configuration, read-only host mounts and disabled normal interop were observed. These integration settings are not a security sandbox."
            if active else
            "Integration policy is saved but not verified active. A normal later stop/start of only Hull Resistance CFD may be needed; VM-wide handlers or incomplete observations can also prevent verification. Setup does not force-stop it or other environments."
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment-id")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        result = inspect()
    else:
        if os.geteuid() != 0:
            raise PermissionError("Writing private WSL policy requires its Linux root account")
        result = configure(args.environment_id or "")
    print("OPENNAOE_ISOLATION_RESULT=" + json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
