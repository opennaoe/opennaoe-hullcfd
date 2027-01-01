# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Frozen cluster handoff and explicitly unverified external result imports.

Archives are data, never executable instructions on import. The workstation
retains its accepted mesh and run inputs. External completion is not inferred
from a log or a successful transfer.
"""

from __future__ import annotations

from shipcfd import command_name

import argparse
import hashlib
import json
import logging
import lzma
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from shipcfd import NATIVE_BUILD, methods
from shipcfd.execution_results import (
    EXECUTION_SCHEMA,
    analyse_execution,
    identifier,
    inventory,
    marker,
    read_marker,
    verify_files,
)
from shipcfd.gui.uploads import copy_stream, private_directory
from shipcfd.post import PostProcessingError
from shipcfd.run_record import (
    RunRecordError,
    _atomic_write,
    _json_bytes,
    _owned,
    _sha,
    load_run_record,
)
from shipcfd.scope import FULL_NAME, NAME, run_scope_lines
from shipcfd.transfer_storage import (
    private_binary_file,
    private_directory_tree,
    require_free_space,
)

EXPORT_SCHEMA = "shipcfd.cluster-export/1"
RETURN_SCHEMA = "shipcfd.cluster-return/1"
IMPORT_SCHEMA = "shipcfd.cluster-import/1"
CHECKPOINT_SCHEMA = "shipcfd.cluster-input-checkpoint/1"
CHECKPOINT_FILE = "cluster-inputs.json"
MAX_ARCHIVE = 512 * 1024 * 1024
MAX_EXPANDED = 1024 * 1024 * 1024
MAX_MEMBER = 256 * 1024 * 1024
MAX_ENTRIES = 10_000
MAX_RATIO = 200
MANIFEST_LIMIT = 8 * 1024 * 1024
EXTERNAL_TERMINATION = {"external": True, "completion_verified": False}
_LOGGER = logging.getLogger(__name__)
CONFIGURATION_NOTE = (
    "Prepared input checkpoints verified; generated mesh, initial/continued fields "
    "and the configuration actually executed remotely remain unverified."
)
_ADJUSTABLE = {
    "case/system/decomposeParDict": "numberOfSubdomains",
    "case/system/decomposeParDict.mesh": "numberOfSubdomains",
    "case/system/decomposeParDict.solve": "numberOfSubdomains",
    "case/system/controlDict": "stopAt",
}
_ZIP_ERRORS = (
    zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError,
    NotImplementedError, RuntimeError,
)


def _tokens(raw):
    """Compare dictionary syntax while allowing the official writer's spacing.

    This is deliberately not a general OpenFOAM parser. Only one top-level
    scalar entry may vary; every other token, including directives, must match.
    """
    text = raw.decode("utf-8")
    pattern = r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|[{}();]|[^\s{}();"/]+'
    result, cursor = [], 0
    for match in re.finditer(pattern, text):
        if text[cursor:match.start()].strip():
            raise RunRecordError("Unsupported changed dictionary syntax")
        token = match.group()
        if not token.startswith(("//", "/*")):
            result.append(token)
        cursor = match.end()
    if text[cursor:].strip():
        raise RunRecordError("Unsupported changed dictionary syntax")
    return result


def _scalar_tokens(raw, key):
    tokens = _tokens(raw)
    depth, locations = 0, []
    for i, token in enumerate(tokens):
        if token in {"{", "("}:
            depth += 1
        elif token in {"}", ")"}:
            depth -= 1
            if depth < 0:
                raise RunRecordError("Unbalanced changed dictionary")
        elif depth == 0 and token == key:
            if i + 2 >= len(tokens) or tokens[i + 2] != ";":
                raise RunRecordError("Ambiguous changed dictionary entry")
            locations.append(i + 1)
    if depth or len(locations) != 1:
        raise RunRecordError("Missing or repeated changed dictionary entry")
    index = locations[0]
    value, tokens[index] = tokens[index], "<approved-scalar>"
    return tokens, value


def _approved_change(name, frozen, actual, *, before_gate):
    key = _ADJUSTABLE.get(name)
    if key is None:
        raise RunRecordError("Frozen cluster input changed: " + name)
    baseline, _ = _scalar_tokens(frozen, key)
    current, value = _scalar_tokens(actual, key)
    if baseline != current:
        raise RunRecordError("Cluster numerical settings changed: " + name)
    if key == "numberOfSubdomains":
        if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
            raise RunRecordError("Invalid cluster MPI process count")
    elif value not in ({"endTime"} if before_gate else {"endTime", "writeNow"}):
        raise RunRecordError("Unsupported cluster continuation control")
    return value


def _frozen_bytes(record, name):
    if name not in _ADJUSTABLE:
        raise RunRecordError("Unexpected adjustable cluster input")
    return _owned(
        record.path.parent, "inputs/generated/" + name.removeprefix("case/")
    ).read_bytes()


def _extra_generated(name):
    # Mesh and live solver fields are explicitly outside this provenance claim.
    # Only known feature-output names may appear beside frozen constant inputs.
    return (
        name.startswith("case/constant/polyMesh/")
        or name == "case/constant/triSurface/hull.eMesh"
        or re.fullmatch(
            r"case/constant/extendedFeatureEdgeMesh/hull(?:_[A-Za-z0-9_]+)?"
            r"\.(?:obj|extendedFeatureEdgeMesh|eMesh)", name
        ) is not None
        or ("/__pycache__/" in name and name.endswith(".pyc"))
    )


def _check_input_namespaces(root, expected):
    for folder in ("record", "engine", "scripts", "case/system", "case/constant", "case/0.orig"):
        for file in _regular_files(root / folder):
            name = file.relative_to(root).as_posix()
            if name not in expected and not _extra_generated(name):
                raise RunRecordError("Unexpected cluster input: " + name)


def _checkpoint_inventory(root, sent, record, *, before_gate):
    _bounded(sent.get("files"))
    entries, seen, adjustments = [], set(), {}
    for item in sent["files"]:
        if (
            set(item) != {"path", "sha256", "size", "mtime_ns"}
            or not isinstance(item.get("path"), str)
            or item["path"] in seen
        ):
            raise RunRecordError("Invalid cluster input inventory")
        name = item["path"]
        _member_path(name)
        seen.add(name)
        file = _owned(root, name)
        current = inventory(root, [file])[0]
        if name in _ADJUSTABLE:
            raw = file.read_bytes()
            _approved_change(name, _frozen_bytes(record, name), raw, before_gate=before_gate)
            adjustments[name] = raw.decode("utf-8")
        elif any(current[k] != item[k] for k in ("sha256", "size")):
            raise RunRecordError("Frozen cluster input changed: " + name)
        entries.append({k: current[k] for k in ("path", "sha256", "size")})
    _check_input_namespaces(root, seen)
    return entries, adjustments


def _validate_checkpoint(data, sent, record, export_sha256):
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "export_sha256", "files", "adjustments", "claim"}
        or data["schema"] != CHECKPOINT_SCHEMA
        or data["export_sha256"] != export_sha256
        or data["claim"] != CONFIGURATION_NOTE
        or not isinstance(data["adjustments"], dict)
    ):
        raise RunRecordError("Malformed cluster input checkpoint")
    _bounded(data["files"])
    expected = {f["path"]: f for f in sent["files"]}
    if set(data["adjustments"]) != set(expected) & set(_ADJUSTABLE):
        raise RunRecordError("Cluster checkpoint adjustments changed")
    seen = set()
    for item in data["files"]:
        if (
            set(item) != {"path", "sha256", "size"}
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None
            or item["path"] in seen or item["path"] not in expected
        ):
            raise RunRecordError("Cluster checkpoint file list changed")
        name = item["path"]
        seen.add(name)
        if name in _ADJUSTABLE:
            value = data["adjustments"][name]
            if not isinstance(value, str):
                raise RunRecordError("Invalid checkpoint dictionary")
            raw = value.encode()
            _approved_change(name, _frozen_bytes(record, name), raw, before_gate=True)
            if item["sha256"] != hashlib.sha256(raw).hexdigest() or item["size"] != len(raw):
                raise RunRecordError("Cluster checkpoint dictionary checksum changed")
        elif any(item[k] != expected[name][k] for k in ("sha256", "size")):
            raise RunRecordError("Cluster checkpoint differs from the frozen export")
    if seen != set(expected):
        raise RunRecordError("Cluster checkpoint input is missing")


def record_input_checkpoint(root):
    """Seal pre-solve configuration after the CLI's successful mesh gate.

    This is a consistency checkpoint, not proof of what a remote job executes.
    Existing checkpoints cannot be silently replaced after a settings change.
    """
    root = Path(root).resolve()
    record, sent = verify_export(root)
    files, adjustments = _checkpoint_inventory(root, sent, record, before_gate=True)
    data = {
        "schema": CHECKPOINT_SCHEMA,
        "export_sha256": _sha(root / "cluster-export.json"),
        "files": files, "adjustments": adjustments, "claim": CONFIGURATION_NOTE,
    }
    path = root / CHECKPOINT_FILE
    if path.exists():
        previous = _json(path)
        if previous != data:
            raise RunRecordError("Pre-solve cluster checkpoint changed; prepare a new export")
    else:
        _atomic_write(path, _json_bytes(data))
    return data


def verify_input_checkpoint(root, record, sent):
    root = Path(root)
    path = root / CHECKPOINT_FILE
    if path.is_symlink() or not path.is_file():
        raise RunRecordError("Pre-solve input checkpoint is missing; run the cluster mesh gate before solving")
    data = _json(path)
    _validate_checkpoint(data, sent, record, _sha(root / "cluster-export.json"))
    files, adjustments = _checkpoint_inventory(root, sent, record, before_gate=False)
    previous = {f["path"]: f for f in data["files"]}
    for item in files:
        name = item["path"]
        if item != previous[name]:
            if name != "case/system/controlDict":
                raise RunRecordError("Cluster input changed after the pre-solve gate: " + name)
            _approved_change(name, data["adjustments"][name].encode(), adjustments[name].encode(), before_gate=False)
    return data


def _json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise RunRecordError("Cluster metadata must be a regular file")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RunRecordError("Duplicate cluster manifest key")
            result[key] = value
        return result

    def constant(value):
        raise RunRecordError("Nonfinite cluster manifest value")

    if path.stat().st_size > MANIFEST_LIMIT:
        raise RunRecordError("Cluster manifest exceeds the supported size")
    return json.loads(
        path.read_bytes(), object_pairs_hook=unique, parse_constant=constant
    )


def _regular_files(root):
    files = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise RunRecordError("Linked cluster files are unsupported")
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode):
            files.append(path)
        elif not stat.S_ISDIR(mode):
            raise RunRecordError("Only regular cluster files are supported")
    return files


def _copy(source, target):
    if source.is_symlink() or not source.is_file():
        raise RunRecordError("Cluster source is not a regular file")
    private_directory_tree(target.parent)
    details = source.stat()
    with source.open("rb") as incoming, private_binary_file(target) as outgoing:
        shutil.copyfileobj(incoming, outgoing)
    # Exported launch scripts still need their owner execute bit. Group/other
    # permissions from the source must not leak into our private staging tree.
    target.chmod(0o600 | (details.st_mode & stat.S_IXUSR))
    os.utime(target, ns=(details.st_atime_ns, details.st_mtime_ns))
    with target.open("rb") as saved:
        os.fsync(saved.fileno())


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _receipt_directory(record, export_id):
    directory = record.path.parent / "cluster_exports" / identifier(export_id)
    for item in (directory.parent, directory):
        if item.is_symlink() or not item.is_dir():
            raise RunRecordError("Saved export storage is missing or linked")
    for name in (
        "export.json",
        "export.json.sha256",
        "archive.json",
        "archive.json.sha256",
        "cluster.zip",
    ):
        file = directory / name
        if file.is_symlink() or not file.is_file():
            raise RunRecordError("Saved export files must be regular files")
        if name != "cluster.zip" and file.stat().st_size > MANIFEST_LIMIT:
            raise RunRecordError("Saved export metadata exceeds the supported size")
    return directory


def _bounded(records):
    if (
        not isinstance(records, list)
        or len(records) > MAX_ENTRIES
        or any(
            not isinstance(f, dict)
            or type(f.get("size")) is not int
            or not 0 <= f["size"] <= MAX_MEMBER
            for f in records
        )
        or sum(f["size"] for f in records) > MAX_EXPANDED
    ):
        raise RunRecordError(
            "Cluster archive exceeds 10,000 files, 256 MiB per file or 1 GiB expanded"
        )


def _zip_files(root, paths, target, *, cancelled=lambda: False):
    with zipfile.ZipFile(
        target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3
    ) as archive:
        for path in sorted(paths):
            if cancelled():
                raise RunRecordError("Application is closing; cluster transfer stopped")
            archive.write(path, path.relative_to(root).as_posix())
            if target.stat().st_size > MAX_ARCHIVE:
                raise RunRecordError("Compressed cluster archive exceeds 512 MiB")
    if target.stat().st_size > MAX_ARCHIVE:
        raise RunRecordError("Compressed cluster archive exceeds 512 MiB")


def _readme(record):
    n = record.spec.n_cores
    scope = "\n".join(run_scope_lines(record.data))
    engine = "compiled x86-64 Linux engine (glibc 2.34 or later and CPython 3.12)" if NATIVE_BUILD else "engine source"
    if NATIVE_BUILD:
        setup = "chmod u+x engine/hullcfd"
        command = "./engine/hullcfd cluster"
    else:
        setup = 'export PYTHONPATH="$PWD/engine${PYTHONPATH:+:$PYTHONPATH}"'
        command = command_name("cluster")
    return f"""# {FULL_NAME} cluster handoff

Run {record.data["run_id"]} · Fn {record.spec.Fn:.12g}
Frozen input SHA-256: {_sha(record.path)}

{scope}

This package contains the prepared case for NEW cluster meshing. It does not
contain or replace an accepted workstation mesh. Keep this directory intact.
Export is not evidence that a cluster job or a CFD validation passed.

## Cluster environment

Use a Linux cluster with Python 3.12, OpenCFD OpenFOAM v2412, Open MPI and Slurm.
The {engine}, version metadata, licence notices and hashed Python dependency
lock are included. The cluster supplies its runtime and OpenFOAM installation;
this handoff includes no solver binaries. In this
extracted directory, create a Python environment using your cluster's supported
Python 3.12 module, then install its libraries (internet/wheel access required):

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r engine/requirements-runtime.lock
{setup}
{command} verify --export-root .
```

Select your allocation and OpenFOAM module line. Adjust the following example to the modules offered on your cluster:

```sh
export SBATCH_ACCOUNT=your-account
export OPENFOAM_MODULES="gcc/12.3 openmpi/4.1.5 openfoam/v2412"
sinfo -o "%c" | sort -u
```

## Mesh, check, then solve

Choose N to fit ONE allocated node. The GUI preparation used {n} MPI processes;
N may differ for new cluster meshing, but MUST be the same for meshing and
solving. Check the core count and available memory on the selected node. This export preserves the
exact GUI speed and solver end/write times; it does not round Fn.

```sh
C="$PWD/case"
N={n}
sbatch --nodes=1 --ntasks="$N" scripts/run_mesh.sh "$C"
# WAIT until the mesh job has finished. Then run the shared mesh gate:
{command} gate --export-root .
# Continue ONLY after the gate prints PASS and exits 0:
SHIPCFD_AUTO_CONTINUE=1 sbatch --nodes=1 --ntasks="$N" --time=06:00:00 scripts/run_solve_time_accurate.sh "$C"
```

The supplied mesh and solve scripts are copied unchanged from this application.
The shared gate checks layer coverage, estimated y+ and mesh validity. The solve
script supports clean wall-time continuation. Review its Slurm logs; submission
or transfer alone does not establish normal completion. Do not submit a solve
when the gate fails. Changing geometry, physical settings or generated mesh
dictionaries requires a newly prepared/exported case. OpenFOAM's decomposition
count and solve continuation controls may be changed by the supplied scripts.
The gate also writes a pre-solve input checkpoint. It freezes the selected
process count; after that, only stopAt endTime/writeNow continuation changes
are allowed. Other numerical, geometry or script edits require a new export.
The standalone mesh script does not add the local controller's automatic mesh
retry. A failed gate remains failed until a new accepted preparation is made.

## Return results

After ALL solve jobs/segments have stopped, pack the returned postProcessing/
and log.* files. Run this in the export directory:

```sh
{command} pack-return --export-root . --output returned-results.zip
```

Copy returned-results.zip to the workstation. Select this same prepared case in
{NAME}, choose Import cluster results, and select the ZIP. The original export
receipt must still exist in that workstation workspace. Files are checked
against their hashes and frozen run record, then the normal post-processing
pipeline analyses them. Imported results are clearly diagnostic: external solver
completion and the actual cluster mesh are unverified. No workstation job state,
saved mesh or original input is overwritten. This package contains your supplied
hull; share it only when you have permission to share that geometry.
The checkpoint verifies the prepared inputs and scripts at the gate and return
steps. It does not verify generated mesh, initial/continued fields or the
configuration actually executed remotely. Imported results cannot automatically
satisfy numerical acceptance, even when these checks pass.

Limits: ZIP <=512 MiB, expanded payload <=1 GiB, <=10,000 files, <=256 MiB per
file, compression ratio <=200:1. Only postProcessing/, log.* and the generated
manifests are imported. Nothing from the archive is executed on the workstation.
"""


def _export_engine_files(root):
    if NATIVE_BUILD:
        from shipcfd.release_runtime import verified_files
        return verified_files(root)
    files = {}
    for folder in ("shipcfd", "templates", "LICENSES"):
        for path in _regular_files(root / folder):
            if "__pycache__" not in path.parts and path.suffix not in {".pyc", ".pyo"}:
                files[path.relative_to(root).as_posix()] = path
    for name in ("requirements-runtime.lock", "requirements-dev.lock",
                 "pyproject.toml", "LICENSE", "LICENSING.md", "LICENSE.GSW-Python-3.6.23.txt", "NOTICE"):
        if (root / name).is_file():
            files[name] = root / name
    return files


def create_export(record_path, *, cancelled=lambda: False):
    record = load_run_record(record_path)
    if record.method != "time_domain":
        # The scripts and instructions of the package run the time-domain mesh and solver.
        raise RunRecordError("Only a time-domain case can be exported for a cluster")
    base = private_directory(record.path.parent / "cluster_exports")
    source = Path(__file__).resolve().parents[1]
    anticipated = 2 * sum(f["size"] for f in record.data["inputs"])
    anticipated += sum(
        p.stat().st_size
        for folder in ("shipcfd", "templates", "LICENSES", "scripts")
        for p in _regular_files(source / folder)
        if "__pycache__" not in p.parts
    )
    require_free_space(base, 2 * anticipated + 4 * MANIFEST_LIMIT)
    export_id = uuid.uuid4().hex
    pending = Path(tempfile.mkdtemp(prefix=".export-", dir=base))
    destination = base / export_id
    payload = pending / "payload"
    payload.mkdir(mode=0o700)
    try:
        # Frozen generated inputs, never the mutable convenience case directory.
        for item in record.data["inputs"]:
            source = _owned(record.path.parent, item["path"])
            _copy(source, payload / "record" / item["path"])
            if item["path"].startswith("inputs/generated/"):
                _copy(
                    source,
                    payload / "case" / item["path"].removeprefix("inputs/generated/"),
                )
        for name in ("input.json", "input.json.sha256"):
            _copy(record.path.parent / name, payload / "record" / name)
        source = Path(__file__).resolve().parents[1]
        for name in ("run_mesh.sh", "run_solve_time_accurate.sh"):
            _copy(source / "scripts" / name, payload / "scripts" / name)
        for name, path in _export_engine_files(source).items():
            _copy(path, payload / "engine" / name)
        _atomic_write(payload / "README.md", _readme(record).encode())
        records = inventory(payload, _regular_files(payload))
        _bounded(records)
        data = {
            "schema": EXPORT_SCHEMA,
            "export_id": export_id,
            "run_id": record.data["run_id"],
            "input_sha256": _sha(record.path),
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "case_source": "frozen_preparation",
            "files": records,
        }
        _atomic_write(payload / "cluster-export.json", _json_bytes(data))
        load_run_record(record.path)
        load_run_record(payload / "record/input.json")
        archive = pending / "cluster.zip"
        _zip_files(payload, _regular_files(payload), archive, cancelled=cancelled)
        verify_files(payload, records, check_mtime=True)
        marker(pending / "export.json", data)
        marker(
            pending / "archive.json",
            {
                "schema": "shipcfd.cluster-archive/1",
                "sha256": _sha(archive),
                "size": archive.stat().st_size,
            },
        )
        with archive.open("rb") as saved:
            os.fsync(saved.fileno())
        shutil.rmtree(payload)
        os.rename(pending, destination)
        _sync_directory(base)
        return destination, data
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def _member_path(name):
    if not isinstance(name, str):
        raise RunRecordError("Unsafe cluster archive path")
    path = PurePosixPath(name)
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 500
        or "\\" in name
        or ":" in name
        or any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in name)
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
        or path.as_posix() != name.rstrip("/")
    ):
        raise RunRecordError("Unsafe cluster archive path")
    return path


def _allowed_output(name):
    path = _member_path(name)
    return (len(path.parts) >= 2 and path.parts[0] == "postProcessing") or (
        len(path.parts) == 1 and path.name.startswith("log.")
    )


def _extract_return(archive_path, target):
    try:
        return _extract_return_checked(archive_path, target)
    except _ZIP_ERRORS as exc:
        raise RunRecordError("Invalid or unsupported returned ZIP data") from exc


def _extract_return_checked(archive_path, target):
    if archive_path.stat().st_size > MAX_ARCHIVE:
        raise RunRecordError("Compressed cluster archive exceeds 512 MiB")
    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise RunRecordError("Choose the returned cluster ZIP") from exc
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES:
            raise RunRecordError("Too many cluster archive entries")
        names, folded, total = set(), set(), 0
        for entry in entries:
            if entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise RunRecordError(
                    "Unsupported ZIP compression; use STORED or DEFLATED members"
                )
            path = _member_path(entry.filename)
            name = path.as_posix()
            mode = entry.external_attr >> 16
            if name in names or name.casefold() in folded:
                raise RunRecordError("Duplicate cluster archive path")
            names.add(name)
            folded.add(name.casefold())
            if (
                entry.flag_bits & 1
                or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                or (stat.S_IFMT(mode) == stat.S_IFDIR and not entry.is_dir())
                or (stat.S_IFMT(mode) == stat.S_IFREG and entry.is_dir())
            ):
                raise RunRecordError(
                    "Encrypted, linked or special archive entries are unsupported"
                )
            if entry.is_dir():
                if path.parts[0] != "postProcessing":
                    raise RunRecordError("Unsupported cluster archive directory")
                continue
            if name not in {
                "cluster-export.json",
                "cluster-return.json",
                CHECKPOINT_FILE,
            } and not _allowed_output(name):
                raise RunRecordError(
                    "Archive may contain only returned postProcessing, logs and transfer manifests"
                )
            total += entry.file_size
            if (
                entry.file_size > MAX_MEMBER
                or total > MAX_EXPANDED
                or (
                    entry.file_size
                    and entry.file_size > MAX_RATIO * max(1, entry.compress_size)
                )
                or (
                    name.endswith(".json")
                    and name in {"cluster-export.json", "cluster-return.json", CHECKPOINT_FILE}
                    and entry.file_size > MANIFEST_LIMIT
                )
            ):
                raise RunRecordError(
                    "Cluster ZIP exceeds file, expanded-size or compression-ratio limits"
                )
        if not {"cluster-export.json", "cluster-return.json", CHECKPOINT_FILE}.issubset(names):
            raise RunRecordError(
                "Transfer manifests are missing; use the export README's pack-return command"
            )
        require_free_space(target, 2 * total)
        for entry in entries:
            if entry.is_dir():
                continue
            path = target / entry.filename
            private_directory_tree(path.parent)
            with archive.open(entry) as incoming, private_binary_file(path) as outgoing:
                remaining = entry.file_size
                while block := incoming.read(min(64 * 1024, remaining + 1)):
                    remaining -= len(block)
                    if remaining < 0:
                        raise RunRecordError(
                            "Cluster ZIP expanded beyond its stated size"
                        )
                    outgoing.write(block)
                if remaining != 0:
                    raise RunRecordError("Incomplete returned file")


def _validate_return_files(root, data):
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "export_sha256", "checkpoint_sha256", "files"}
        or data["schema"] != RETURN_SCHEMA
        or not isinstance(data["files"], list)
    ):
        raise RunRecordError("Malformed cluster return manifest")
    _bounded(data["files"])
    expected = set()
    for entry in data["files"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "sha256", "size", "mtime_ns"}
            or not _allowed_output(entry["path"])
            or entry["path"] in expected
            or type(entry["mtime_ns"]) is not int
            or not 0 <= entry["mtime_ns"] <= 9_000_000_000_000_000_000
        ):
            raise RunRecordError("Malformed returned file inventory")
        expected.add(entry["path"])
    actual = {p.relative_to(root).as_posix() for p in _regular_files(root)}
    if actual != expected | {"cluster-export.json", "cluster-return.json", CHECKPOINT_FILE}:
        raise RunRecordError("Returned file list differs from its manifest")
    if not any(p.startswith("postProcessing/") for p in expected):
        raise RunRecordError("The return package has no postProcessing results")
    verify_files(root, data["files"])
    for entry in data["files"]:
        path = _owned(root, entry["path"])
        os.utime(path, ns=(entry["mtime_ns"], entry["mtime_ns"]))
    verify_files(root, data["files"], check_mtime=True)


def _content_digest(returned):
    """Same export and returned bytes, independent of ZIP and mtime metadata.

    This is a storage duplicate key, not proof of remote execution. A new
    checkpoint with identical output bytes is still the same returned payload.
    """
    if (
        not isinstance(returned, dict)
        or returned.get("schema") != RETURN_SCHEMA
        or not isinstance(returned.get("export_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", returned["export_sha256"]) is None
    ):
        raise RunRecordError("Invalid returned-content identity")
    _bounded(returned.get("files"))
    files, seen = [], set()
    for item in returned["files"]:
        name, digest = item.get("path"), item.get("sha256")
        if (
            not isinstance(name, str)
            or not _allowed_output(name)
            or name in seen
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            raise RunRecordError("Invalid returned-content identity")
        seen.add(name)
        files.append({"path": name, "sha256": digest, "size": item["size"]})
    return hashlib.sha256(_json_bytes({
        "schema": "shipcfd.cluster-content/1",
        "export_sha256": returned["export_sha256"],
        "files": sorted(files, key=lambda item: item["path"]),
    })).hexdigest()


def _previous_metadata(directory, name, *, limit=MANIFEST_LIMIT):
    """Bounded metadata read without following links or opening a FIFO.

    Previous executions may be damaged. They are not reasons to traverse
    unusual storage or wait on a special file during a new import.
    """
    path = directory
    for part in PurePosixPath(name).parts[:-1]:
        path = path / part
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise RunRecordError("Uncertain previous import metadata")
    path = directory / name
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1 or details.st_size > limit:
        raise RunRecordError("Uncertain previous import metadata")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_size > limit
            or (opened.st_dev, opened.st_ino) != (details.st_dev, details.st_ino)
        ):
            raise RunRecordError("Previous import metadata changed while opening")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise RunRecordError("Previous import metadata exceeds its size limit")
    return raw


def _reject_duplicate(base, record, content_digest):
    def retained_unchecked(directory):
        _LOGGER.warning(
            "Saved execution %s could not be checked for duplicate results; "
            "its files are retained. Review its saved records before reuse.",
            directory.name,
        )

    input_digest = _sha(record.path)
    for directory in base.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            continue
        if directory.is_symlink() or not directory.is_dir():
            # Uncertain older storage is retained, never traversed or repaired
            # while receiving a different, independently validated result.
            retained_unchecked(directory)
            continue
        try:
            raw = _previous_metadata(directory, "execution.json")
            checksum = _previous_metadata(directory, "execution.json.sha256", limit=64)
            if hashlib.sha256(raw).hexdigest().encode() != checksum:
                raise RunRecordError("Previous import marker checksum changed")
            existing = json.loads(raw)
            if (
                not isinstance(existing, dict)
                or existing.get("schema") != EXECUTION_SCHEMA
            ):
                raise RunRecordError("Invalid previous execution marker")
            if existing.get("origin") != "cluster_import":
                continue
            if (
                existing.get("execution_id") != directory.name
                or existing.get("run_id") != record.data["run_id"]
                or existing.get("input_sha256") != input_digest
            ):
                raise RunRecordError("Previous import identity does not match its run")
            # The sealed returned-file inventory is sufficient for the key.
            # Do not depend on the unrelated import receipt being readable.
            matches = [item for item in existing["files"]
                       if item["path"] == "proofs/cluster-return.json"]
            if len(matches) != 1:
                raise RunRecordError("Previous import inventory is incomplete")
            raw = _previous_metadata(directory, "proofs/cluster-return.json")
            if (len(raw) != matches[0]["size"]
                    or hashlib.sha256(raw).hexdigest() != matches[0]["sha256"]):
                raise RunRecordError("Previous import inventory checksum changed")
            previous = _content_digest(json.loads(raw))
        except (RunRecordError, OSError, ValueError, KeyError, TypeError, RecursionError):
            # A damaged old record cannot identify a duplicate. Leave it in
            # place; it must not prevent importing a healthy new result.
            retained_unchecked(directory)
            continue
        if previous == content_digest:
            raise RunRecordError(
                "This cluster result content has already been imported; "
                "use its retained execution (repair damaged records if needed)"
            )


def import_return(record_path, archive_path, *, export_id=None):
    record = load_run_record(record_path)
    archive_path = Path(archive_path)
    digest = _sha(archive_path)
    execution_id = uuid.uuid4().hex
    base = private_directory(record.path.parent / "executions")
    pending = Path(tempfile.mkdtemp(prefix=".import-", dir=base))
    try:
        extracted = pending / "returned"
        extracted.mkdir(mode=0o700)
        _extract_return(Path(archive_path), extracted)
        sent, returned = (
            _json(extracted / "cluster-export.json"),
            _json(extracted / "cluster-return.json"),
        )
        if not isinstance(sent, dict) or not isinstance(returned, dict):
            raise RunRecordError("Malformed export manifest")
        identity = identifier(sent.get("export_id"))
        if export_id is not None and identity != identifier(export_id):
            raise RunRecordError("Return belongs to another cluster export")
        receipt = _receipt_directory(record, identity) / "export.json"
        if receipt.is_symlink() or not receipt.is_file():
            raise RunRecordError(
                "This workspace has no matching export receipt; open the original project"
            )
        local = read_marker(receipt, EXPORT_SCHEMA)
        if (
            sent != local
            or _sha(extracted / "cluster-export.json") != _sha(receipt)
            or sent["run_id"] != record.data["run_id"]
            or sent["input_sha256"] != _sha(record.path)
            or returned.get("export_sha256") != _sha(extracted / "cluster-export.json")
        ):
            raise RunRecordError(
                "Cluster return does not match the locally recorded export and inputs"
            )
        _validate_return_files(extracted, returned)
        checkpoint = _json(extracted / CHECKPOINT_FILE)
        if returned.get("checkpoint_sha256") != _sha(extracted / CHECKPOINT_FILE):
            raise RunRecordError("Cluster pre-solve checkpoint checksum changed")
        _validate_checkpoint(checkpoint, local, record, _sha(receipt))
        _reject_duplicate(base, record, _content_digest(returned))
        outputs, proofs = pending / "outputs", pending / "proofs"
        outputs.mkdir(mode=0o700)
        proofs.mkdir(mode=0o700)
        for item in returned["files"]:
            _copy(_owned(extracted, item["path"]), outputs / item["path"])
        for name in ("cluster-export.json", "cluster-return.json", CHECKPOINT_FILE):
            _copy(extracted / name, proofs / name)
        proof = {
            "schema": IMPORT_SCHEMA,
            "export_id": identity,
            "run_id": record.data["run_id"],
            "input_sha256": _sha(record.path),
            "archive_sha256": digest,
            "export_sha256": _sha(proofs / "cluster-export.json"),
            "return_sha256": _sha(proofs / "cluster-return.json"),
            "checkpoint_sha256": _sha(proofs / CHECKPOINT_FILE),
            "completion_verified": False,
        }
        _atomic_write(proofs / "cluster-import.json", _json_bytes(proof))
        shutil.rmtree(extracted)
        data = {
            "schema": EXECUTION_SCHEMA,
            "execution_id": execution_id,
            "run_id": record.data["run_id"],
            "input_sha256": _sha(record.path),
            "origin": "cluster_import",
            "outcome": "unverified",
            "termination": EXTERNAL_TERMINATION,
            "mesh_yplus_estimate": record.manifest.domain.yplus_estimate,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "files": inventory(pending, _regular_files(pending)),
        }
        verify_import_execution(record, pending, data, check_mtime=True)
        if _sha(archive_path) != digest:
            raise RunRecordError("Cluster results archive changed during import")
        load_run_record(record.path)
        for folder in [p for p in pending.rglob("*") if p.is_dir()] + [pending]:
            _sync_directory(folder)
        marker(pending / "execution.json", data)
        destination = base / execution_id
        os.rename(pending, destination)
        _sync_directory(base)
        result = {
            k: data[k]
            for k in ("run_id", "input_sha256", "execution_id", "origin", "outcome")
        }
        result["analysis_id"] = None
        try:
            analysis = analyse_execution(record.path, execution_id, diagnostic=True)
            result["analysis_id"] = analysis.name
        except (RunRecordError, PostProcessingError, ValueError, OSError) as exc:
            # Preserve transferred evidence even if force data cannot be analysed.
            result["analysis_error"] = str(exc)
        return result
    except _ZIP_ERRORS as exc:
        raise RunRecordError("Invalid or unsupported returned ZIP") from exc
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def verify_import_execution(record, root, data, *, check_mtime=False):
    """Validation hook for the shared preserved-execution loader."""
    proof = _json(root / "proofs/cluster-import.json")
    sent = _json(root / "proofs/cluster-export.json")
    returned = _json(root / "proofs/cluster-return.json")
    # Existing imports from the earlier transfer format remain readable and
    # explicitly diagnostic. New imports always require the checkpoint above.
    checkpoint = isinstance(proof, dict) and "checkpoint_sha256" in proof
    proof_keys = {
        "schema", "export_id", "run_id", "input_sha256", "archive_sha256",
        "export_sha256", "return_sha256", "completion_verified",
    } | ({"checkpoint_sha256"} if checkpoint else set())
    if (
        not isinstance(proof, dict)
        or not isinstance(sent, dict)
        or not isinstance(returned, dict)
        or set(proof) != proof_keys
        or proof["schema"] != IMPORT_SCHEMA
        or proof["completion_verified"] is not False
        or data["origin"] != "cluster_import"
        or data["outcome"] != "unverified"
        or data["termination"] != EXTERNAL_TERMINATION
        or proof["run_id"] != record.data["run_id"]
        or proof["input_sha256"] != _sha(record.path)
        or sent.get("schema") != EXPORT_SCHEMA
        or sent.get("run_id") != proof["run_id"]
        or sent.get("input_sha256") != proof["input_sha256"]
        or sent.get("export_id") != proof["export_id"]
        or proof["export_sha256"] != _sha(root / "proofs/cluster-export.json")
        or proof["return_sha256"] != _sha(root / "proofs/cluster-return.json")
        or returned.get("schema") != RETURN_SCHEMA
        or returned.get("export_sha256") != proof["export_sha256"]
        or checkpoint != ("checkpoint_sha256" in returned)
    ):
        raise RunRecordError("External execution provenance is inconsistent")
    identifier(proof["export_id"])
    if checkpoint:
        if (
            proof["checkpoint_sha256"] != _sha(root / "proofs" / CHECKPOINT_FILE)
            or returned["checkpoint_sha256"] != proof["checkpoint_sha256"]
        ):
            raise RunRecordError("External checkpoint provenance is inconsistent")
        _validate_checkpoint(
            _json(root / "proofs" / CHECKPOINT_FILE), sent, record,
            proof["export_sha256"],
        )
    _bounded(returned.get("files"))
    for item in returned["files"]:
        if not _allowed_output(item["path"]):
            raise RunRecordError("Unsupported imported execution output")
    verify_files(root / "outputs", returned["files"], check_mtime=check_mtime)
    if {
        p.relative_to(root / "outputs").as_posix()
        for p in _regular_files(root / "outputs")
    } != {p["path"] for p in returned["files"]}:
        raise RunRecordError("Imported output inventory changed")


class ClusterManager:
    def __init__(self, execution):
        self.execution = execution

    def export(self, request):
        if not isinstance(request, dict) or set(request) != {"run_id", "input_sha256"}:
            raise RunRecordError("Unsupported cluster export request")
        with self.execution.results.lock:
            record = self.execution.results.record(request["run_id"])
            if record.method == methods.QUICK_ESTIMATE:
                raise RunRecordError("The cluster scripts use the Time-domain solver. Run Quick estimate locally.")
            if _sha(record.path) != request["input_sha256"]:
                raise RunRecordError("Stale run checksum; refresh the selected case")
            _, data = create_export(
                record.path, cancelled=self.execution.closing.is_set
            )
        return {
            "run_id": data["run_id"],
            "export_id": data["export_id"],
            "filename": f"HullCFD-cluster-{data['run_id'][:12]}.zip",
            "download_url": f"/api/v1/cluster-export?run_id={data['run_id']}&export_id={data['export_id']}",
        }

    def download(self, run_id, export_id):
        record = self.execution.results.record(run_id)
        directory = _receipt_directory(record, export_id)
        receipt = read_marker(directory / "export.json", EXPORT_SCHEMA)
        info = read_marker(directory / "archive.json", "shipcfd.cluster-archive/1")
        archive = directory / "cluster.zip"
        if (
            directory.is_symlink()
            or archive.is_symlink()
            or type(info.get("size")) is not int
            or not 0 < info["size"] <= MAX_ARCHIVE
            or receipt["run_id"] != run_id
            or receipt["input_sha256"] != _sha(record.path)
            or archive.stat().st_size != info["size"]
            or _sha(archive) != info["sha256"]
        ):
            raise RunRecordError("Saved cluster export changed")
        return archive, "application/zip", f"HullCFD-cluster-{run_id[:12]}.zip"

    def import_stream(self, run_id, stream, length, *, export_id=None):
        record = self.execution.results.record(run_id)
        if record.method == methods.QUICK_ESTIMATE:
            raise RunRecordError("This build reads Quick estimates from local runs only.")
        staging = private_directory(record.path.parent / "cluster_returns")
        target = staging / (".receiving-" + uuid.uuid4().hex + ".zip")
        require_free_space(staging, length)
        try:
            copy_stream(
                stream,
                target,
                length,
                limit=MAX_ARCHIVE,
                cancelled=self.execution.closing.is_set,
            )
            with self.execution.results.lock:
                return import_return(record.path, target, export_id=export_id)
        finally:
            target.unlink(missing_ok=True)


def verify_export(root):
    root = Path(root).resolve()
    data = _json(root / "cluster-export.json")
    if data.get("schema") != EXPORT_SCHEMA:
        raise RunRecordError("Unsupported export manifest")
    record = load_run_record(root / "record/input.json")
    if data["run_id"] != record.data["run_id"] or data["input_sha256"] != _sha(
        record.path
    ):
        raise RunRecordError("Exported record identity changed")
    _checkpoint_inventory(root, data, record, before_gate=False)
    return record, data


def pack_return(root, output):
    root, output = Path(root).resolve(), Path(output).resolve()
    record, sent = verify_export(root)
    verify_input_checkpoint(root, record, sent)
    case = root / "case"
    files = _regular_files(case / "postProcessing") + [
        p for p in case.glob("log.*") if p.is_file() or p.is_symlink()
    ]
    if not files or not (case / "postProcessing").is_dir():
        raise RunRecordError("No postProcessing results to return")
    records = inventory(case, files)
    _bounded(records)
    require_free_space(root, 4 * sum(f["size"] for f in records) + 4 * MANIFEST_LIMIT)
    with tempfile.TemporaryDirectory(prefix=".packing-", dir=root) as temporary:
        target = Path(temporary)
        for source in files:
            _copy(source, target / source.relative_to(case))
        _copy(root / "cluster-export.json", target / "cluster-export.json")
        _copy(root / CHECKPOINT_FILE, target / CHECKPOINT_FILE)
        _atomic_write(
            target / "cluster-return.json",
            _json_bytes(
                {
                    "schema": RETURN_SCHEMA,
                    "export_sha256": _sha(target / "cluster-export.json"),
                    "checkpoint_sha256": _sha(target / CHECKPOINT_FILE),
                    "files": records,
                }
            ),
        )
        verify_files(case, records, check_mtime=True)
        verify_files(target, records, check_mtime=True)
        verify_input_checkpoint(root, record, sent)
        if output.exists():
            raise RunRecordError("Return ZIP already exists; choose another filename")
        partial = target / ".returned.zip"
        _zip_files(target, _regular_files(target), partial)
        # Enforce precisely the same bounds as the receiving workstation.
        checked = target / ".checked"
        checked.mkdir()
        _extract_return(partial, checked)
        _validate_return_files(checked, _json(checked / "cluster-return.json"))
        # Exclusive creation prevents replacing a pre-existing user file.
        with partial.open("rb") as incoming, output.open("xb") as outgoing:
            shutil.copyfileobj(incoming, outgoing, 64 * 1024)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify, mesh-check or return a frozen cluster handoff"
    )
    parser.add_argument("action", choices=("verify", "gate", "pack-return"))
    parser.add_argument("--export-root", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        record, data = verify_export(args.export_root)
        if args.action == "verify":
            verify_files(args.export_root.resolve(), data["files"])
            print("Export files and frozen preparation checksums verified.")
        elif args.action == "gate":
            from shipcfd.mesh_gate import evaluate_mesh_gate

            # The frozen resolved value avoids the legacy CLI's rounded Fn name.
            result = evaluate_mesh_gate(
                args.export_root.resolve() / "case",
                record.manifest.domain.yplus_estimate,
            )
            if result.passed:
                record_input_checkpoint(args.export_root)
            print(("PASS: " if result.passed else "FAIL: ") + result.reason)
            return 0 if result.passed else 5
        else:
            if args.output is None:
                parser.error("pack-return requires --output")
            print(pack_return(args.export_root, args.output))
    except Exception as exc:  # noqa: BLE001 — concise CLI errors, no solver launch
        print(f"Cluster handoff failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
