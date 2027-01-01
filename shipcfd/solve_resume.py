# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Inspect complete saved writes and prepare an isolated continuation segment.

Checks every rank and parses ordinary ASCII/binary OpenFOAM fields against the
sealed mesh. Originals are never changed. A continuation copies one complete
write and useful histories; later partial writes remain in the source version.
"""

from __future__ import annotations

import copy
import hashlib
import math
import re
import stat
from pathlib import Path

from shipcfd.foam_checkpoint import (
    AUXILIARY_PROPERTIES,
    FieldReadError,
    _Reader,
    field_schema,
    mesh_sizes,
    saved_field_schema,
    validate_field,
)
from shipcfd import animation_frames
from shipcfd.native_worker import case_paths


class ResumeError(ValueError):
    pass


def autosave_policy(case, *, end_time, write_interval):
    """Verify the actual frozen controls before a long native solve starts.

    This establishes the configured save schedule, not proof that a future
    write has completed. The checkpoint reader proves complete saved writes.
    """
    try:
        # Use the same frozen settings as the production dictionary generator,
        # not a second independent retention constant in the launch gate.
        from shipcfd.meshing import TA_NUMERICS

        expected_retention = TA_NUMERICS.purge_write
        path = Path(case) / "system/controlDict"
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("Solver controls exceed the supported size")
        with path.open("rb") as stream:
            reader = _Reader(stream)
            if reader.header("controlDict")["class"] != ["dictionary"]:
                raise ValueError("Solver controls are not a dictionary")
            values = reader.dictionary()

        def scalar(key):
            terms = values.get(key)
            if not isinstance(terms, list) or len(terms) != 1 or not isinstance(terms[0], str):
                raise ValueError(f"Expected one literal {key} value")
            return terms[0]

        if scalar("writeControl") != "adjustableRunTime":
            raise ValueError("Field saves must follow physical simulation time")
        for key, expected in (("endTime", end_time), ("writeInterval", write_interval)):
            actual = float(scalar(key))
            if not (math.isfinite(expected) and expected > 0 and math.isfinite(actual)
                    and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-15)):
                raise ValueError(f"Saved {key} differs from this case's saved solver settings")
        if scalar("writeCompression") != "off":
            raise ValueError("Compressed fields are not supported by checkpoint verification")
        retention = scalar("purgeWrite")
        if not re.fullmatch(r"\d+", retention):
            raise ValueError("Invalid saved-field retention count")
        if int(retention) != expected_retention:
            raise ValueError(
                f"Saved purgeWrite must retain {expected_retention} scheduled writes "
                "for the fixed, time-accurate solver settings"
            )
        return {
            # Version 2 names the descriptive field retention_settings. Older
            # receipts remain unchanged; the field-saving policy is identical.
            "schema": "shipcfd.autosave-policy/2",
            "write_control": "adjustableRunTime",
            "interval_s": write_interval,
            "end_time_s": end_time,
            "retained_saves": int(retention),
            "retention_settings": "fixed/time_accurate",
            "expected_retained_saves": expected_retention,
            "configured_not_yet_verified": True,
        }
    except (OSError, ValueError) as exc:
        raise ResumeError("Automatic field saving could not be verified: " + str(exc)) from exc


def checkpoint_matches(saved, current, *, copied=False):
    """Permit only a derived v1→v2 semantic upgrade, never changed field bytes.

    The caller still verifies the anchored launch/mesh/field proofs and the
    complete source inventory. New inspection has already checked dimensions.
    Every previous path, byte hash, count, time and metadata value must agree.
    A copied one-checkpoint case intentionally omits older partial directories.
    """
    if current is None:
        return False
    compared = current
    if (
        saved.get("validation") == "parsed-openfoam-fields/1"
        and current.get("validation") == "parsed-openfoam-fields/2"
    ):
        compared = copy.deepcopy(current)
        compared["validation"] = "parsed-openfoam-fields/1"
        for field in compared["fields"]:
            field.pop("dimensions", None)
    if copied:
        return all(
            saved.get(key) == compared.get(key)
            for key in ("time", "time_names", "n_cores", "fields", "validation")
        )
    return saved == compared


def verify_launch_inputs(case, request, check=None):
    """Physical inputs remain the launch authority, never freshly sealed edits."""

    def immutable(relative):
        parts = Path(relative).parts
        return (
            bool(parts)
            and parts[0] in {"system", "constant", "0.orig"}
            and "polyMesh" not in parts
        )

    expected = {
        item["path"].removeprefix("case/"): item
        for item in request["case_files"]
        if item["path"].startswith("case/")
        and immutable(item["path"].removeprefix("case/"))
    }
    files = [p for p in case.rglob("*") if p.is_file() or p.is_symlink()]
    actual = {
        p.relative_to(case).as_posix(): p
        for p in files
        if immutable(p.relative_to(case).as_posix())
    }
    if set(actual) != set(expected):
        raise ResumeError("Immutable solve input file set changed after launch")
    for relative, path in actual.items():
        if check:
            check()
        if path.is_symlink():
            raise ResumeError("Linked solve inputs cannot be continued")
        if relative == "system/controlDict":
            original = request.get("control_dict")
            if not isinstance(original, str):
                raise ResumeError("Frozen solver-control text is unavailable")
            if path.stat().st_size > len(original.encode()) + 32:
                raise ResumeError("Solver controls changed after launch")
            try:
                text = path.read_text()
            except UnicodeError as exc:
                raise ResumeError("Solver controls changed after launch") from exc

            # stopAt alone may change for a graceful stop; every other byte is
            # retained. Restart resets this setting in the isolated new copy.
            def normalized(value):
                changed, count = re.subn(
                    r"(?m)^(stopAt\s+)(endTime|writeNow|noWriteNow|nextWrite)\s*;",
                    r"\g<1>endTime;",
                    value,
                )
                if count != 1:
                    raise ResumeError(
                        "Unsupported stopAt change in saved solver controls"
                    )
                return changed

            if normalized(text) != normalized(original):
                raise ResumeError("Solver controls changed after launch")
        else:
            if path.stat().st_size != expected[relative]["size"]:
                raise ResumeError(
                    f"Immutable solve input changed after launch: {relative}"
                )
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    if check:
                        check()
                    digest.update(chunk)
            if digest.hexdigest() != expected[relative]["sha256"]:
                raise ResumeError(
                    f"Immutable solve input changed after launch: {relative}"
                )


def _times(parent):
    result = {}
    for path in parent.iterdir():
        if path.is_symlink():
            raise ResumeError("Linked solve files cannot be resumed")
        try:
            time = float(path.name)
        except ValueError:
            continue
        if not math.isfinite(time) or time < 0:
            continue
        if time in result:
            raise ResumeError("Ambiguous duplicate saved time names")
        result[time] = path
    return result


def _fields(folder):
    if not folder.is_dir() or folder.is_symlink():
        return None
    paths = list(folder.rglob("*"))
    if any(p.is_symlink() for p in paths):
        raise ResumeError("Linked saved fields cannot be resumed")
    # The validated solve script checks every file, including uniform/time.
    if any(not p.is_dir() and not stat.S_ISREG(p.lstat().st_mode) for p in paths):
        raise ResumeError("Nonregular saved fields cannot be resumed")
    return {p.relative_to(folder).as_posix(): p for p in paths if p.is_file()}


def inspect_checkpoint(case: Path, n_cores: int, check=None, *, diagnostics=None, at_time=None, allowed_patch_types=None):
    """Return the latest parsed complete positive write and omitted later times.

    A complete-looking footer alone is insufficient. Each required field must
    have the expected class, finite values, a complete dictionary and an
    internal list consistent with that rank's initialized mesh. Byte hashes
    identify exactly the files accepted by this inspection.
    """
    case = Path(case)
    def rejected_file(path, reason):
        if diagnostics is not None and len(diagnostics) < 24:
            diagnostics.append({"path": str(path.relative_to(case)), "reason": str(reason)[:600]})
    if case.is_symlink() or any(p.is_symlink() for p in case.glob("processor*")):
        raise ResumeError("Linked saved case or processor layout cannot be resumed")
    if type(n_cores) is not int or n_cores < 1:
        raise ResumeError("Invalid frozen process count")
    expected_ranks = {f"processor{i}" for i in range(n_cores)} if n_cores > 1 else set()
    actual_ranks = {p.name for p in case.glob("processor*") if p.is_dir()}
    if actual_ranks != expected_ranks:
        raise ResumeError(
            "Saved processor layout differs from the frozen process count"
        )
    parents = (
        [case / f"processor{i}" for i in range(n_cores)] if n_cores > 1 else [case]
    )
    times = [_times(parent) for parent in parents]
    # interFoam's adaptive timestep/index is part of a restart. Time::writeTimeDict
    # writes <time>/uniform/time before the registered fields (OpenCFD v2412
    # TimeIO.C); a field-only directory is not a complete saved state.
    required = _fields(case / "0.orig")
    if not required:
        raise ResumeError("Frozen initial fields are unavailable")
    try:
        schemas = {name: field_schema(path, check) for name, path in required.items()}
        sizes = [mesh_sizes(parent, check) for parent in parents]
    except TimeoutError:
        raise
    except (OSError, FieldReadError) as exc:
        raise ResumeError(
            "Initialized mesh or frozen field headers cannot be read: " + str(exc)
        ) from exc
    candidates = sorted({t for rank in times for t in rank if t > 0}, reverse=True)
    if at_time is not None:
        if type(at_time) not in (int, float) or not math.isfinite(at_time) or at_time <= 0:
            raise ResumeError("Select a finite positive saved time")
        candidates = [t for t in candidates if t == at_time]
    rejected = []
    for t in candidates:
        if check:
            check()
        good = True
        rank_fields = None
        rank_shapes = None
        accepted = []
        if len({rank[t].name for rank in times if t in rank}) != 1:
            rejected_file(case, f"Saved time {t:g} has inconsistent names across ranks")
            good = False
        for index, rank in enumerate(times):
            if not good:
                break
            if t not in rank:
                rejected_file(parents[index], f"Saved time {t:g} is missing on this rank")
                good = False
                break
            fields = _fields(rank[t])
            if not fields or not (set(required) | {"uniform/time"}).issubset(fields):
                missing = sorted((set(required) | {"uniform/time"}) - set(fields or {}))
                rejected_file(rank[t], "Missing saved fields: " + ", ".join(missing[:12]))
                good = False
                break
            physical_fields = set(fields) - {AUXILIARY_PROPERTIES}
            if rank_fields is not None and physical_fields != rank_fields:
                rejected_file(rank[t], "Saved physical field names differ between ranks")
                good = False
                break
            rank_fields = physical_fields
            # Report all unsupported names together. One unsupported name per
            # repair cycle concealed the rest of a real solver's inventory.
            field_schemas = {name: saved_field_schema(name, schemas) for name in fields}
            unsupported = sorted(
                name for name, schema in field_schemas.items()
                if schema is None and name not in {"uniform/time", AUXILIARY_PROPERTIES}
            )
            if unsupported:
                for name in unsupported:
                    rejected_file(fields[name], "Unsupported additional saved restart field: " + name)
                good = False
                break
            for name, field in sorted(fields.items()):
                if check:
                    check()
                before = field.stat()
                if before.st_size == 0 or before.st_nlink != 1:
                    rejected_file(field, "Saved field is empty or has multiple hard links")
                    good = False
                    break
                try:
                    schema = field_schemas[name]
                    parsed = validate_field(
                        field,
                        time_value=t,
                        sizes=sizes[index],
                        expected_class=schema["class"] if schema else "dictionary",
                        expected_dimensions=schema["dimensions"] if schema else None,
                        auxiliary_properties=name == AUXILIARY_PROPERTIES,
                        allowed_patch_types=allowed_patch_types,
                        check=check,
                    )
                    digest = hashlib.sha256()
                    with field.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            if check:
                                check()
                            digest.update(chunk)
                    after = field.stat()
                    identity = lambda x: (
                        x.st_dev,
                        x.st_ino,
                        x.st_size,
                        x.st_mtime_ns,
                        x.st_ctime_ns,
                    )
                    if identity(before) != identity(after):
                        raise ResumeError(
                            "Saved field changed during checkpoint inspection"
                        )
                    accepted.append(
                        {
                            "path": field.relative_to(case).as_posix(),
                            "size": after.st_size,
                            "sha256": digest.hexdigest(),
                            **parsed,
                        }
                    )
                except (FieldReadError, UnicodeError) as exc:
                    rejected_file(field, exc)
                    good = False
                    break
            if not good:
                break
            shape = {
                item["path"].removeprefix(rank[t].relative_to(case).as_posix() + "/"): {
                    k: v
                    for k, v in item.items()
                    if k in {"class", "dimensions", "time_index", "delta_t", "delta_t0", "uniform_value"}
                }
                for item in accepted
                if Path(item["path"]).is_relative_to(rank[t].relative_to(case))
                and item.get("auxiliary") != "functionObjectProperties"
            }
            if rank_shapes is not None and rank_shapes != shape:
                rejected_file(rank[t], "Saved field dimensions or restart-time metadata differ between ranks")
                good = False
                break
            rank_shapes = shape
        if good:
            return {
                "time": t,
                "time_names": [rank[t].name for rank in times],
                "n_cores": n_cores,
                "quarantine": rejected,
                "fields": accepted,
                "validation": "parsed-openfoam-fields/2",
            }
        rejected.extend(
            rank[t].relative_to(case).as_posix() for rank in times if t in rank
        )
    return None


def continuation_paths(case: Path, checkpoint):
    """Select one checkpoint, initialized meshes and small text histories.

    Surface/volume samples and all other saved field times remain available in
    the original version, except the animation frames of the ten seconds up to
    the checkpoint, which are copied. No hard links connect the
    writable new segment to it.
    """
    prefixes = {"constant", "system", "0.orig"}
    selected = set()
    for index, name in enumerate(checkpoint["time_names"]):
        selected.add((f"processor{index}/" if checkpoint["n_cores"] > 1 else "") + name)
    for path in case_paths(case):
        if path.is_symlink():
            raise ResumeError("Linked solve outputs cannot be continued")
        if not path.is_file():
            continue
        parts = path.relative_to(case).parts
        if (
            parts[0] in prefixes
            or len(parts) > 2
            and re.fullmatch(r"processor\d+", parts[0])
            and parts[1] == "constant"
            or any(path.is_relative_to(case / prefix) for prefix in selected)
            or (
                len(parts) >= 4
                and parts[0] == "postProcessing"
                and parts[1]
                in {
                    "forces",
                    "yPlus",
                    "solverInfo",
                    "residuals",
                    "sixDoFRigidBodyState",
                }
                and path.suffix == ".dat"
            )
            or len(parts) == 1
            and (
                path.name.startswith("All")
                or path.name == ".shipcfd_mesh_reconstruction"
            )
            # Animation frames of the ten seconds up to the checkpoint, so that the
            # continuation's Animation covers its own last ten seconds.
            or (
                len(parts) == 4
                and parts[0] == "postProcessing"
                and parts[1] == "animation"
                and parts[3] == "interface.vtp"
                and animation_frames.copied(parts[2], checkpoint["time"], checkpoint["time_names"])
            )
        ):
            yield path


def continued_controls(text: str, *, end_time=None, write_interval=None, start_time=None) -> str:
    """A continuation's controlDict: ``text`` with its new end time and write interval.

    The values are written with 15 significant digits, so a duration entered with more
    digits than the templates' six is kept. Animation frames, where ``text`` saves them, are
    set for the run from ``start_time`` (the checkpoint) to the end time as written.
    The continuation's record (``run_record.prepare_run``) and the case that runs
    (``prepare_continuation``) both take their lines from this function, from the same
    values, so the two are the same.
    """
    controls = []
    if end_time is not None:
        if not math.isfinite(end_time) or (start_time is not None and end_time <= start_time):
            raise ResumeError("Continuation end time must follow the saved checkpoint")
        controls.append(("endTime", format(end_time, ".15g")))
    if write_interval is not None:
        if not math.isfinite(write_interval) or write_interval <= 0:
            raise ResumeError("Continuation write interval must be positive")
        controls.append(("writeInterval", format(write_interval, ".15g")))
    for key, value in controls:
        text, count = re.subn(rf"(?m)^({key}\s+)[^;\n]+\s*;", rf"\g<1>{value};", text)
        if count != 1:
            raise ResumeError(f"Expected one {key} setting in frozen solver controls")
    if animation_frames.present(text):
        if end_time is None or start_time is None:
            raise ResumeError("Animation frames need the continuation's checkpoint and end time")
        try:
            text = animation_frames.for_run(text, float(format(end_time, ".15g")), start_time)
        except ValueError as exc:
            raise ResumeError(str(exc)) from exc
    return text


def prepare_continuation(
    case: Path, checkpoint, segment_id: str, *, end_time=None, write_interval=None
):
    """Edit only a new, checked one-write copy and record its restart controls."""
    if not re.fullmatch(r"[0-9a-f]{32}", segment_id):
        raise ResumeError("Invalid continuation segment identity")
    current = inspect_checkpoint(case, checkpoint["n_cores"])
    if not checkpoint_matches(checkpoint, current, copied=True):
        raise ResumeError("Saved checkpoint changed while copying")
    for relative in checkpoint["quarantine"]:
        source = case / relative
        if not source.exists():
            continue  # Omitted by the one-checkpoint copy; original retained.
        destination = source.with_name(source.name + ".incomplete_" + segment_id)
        if destination.exists():
            raise ResumeError("Continuation quarantine destination already exists")
        source.rename(destination)
    logs = case / "previous-segments" / segment_id
    logs.mkdir(parents=True, exist_ok=False)
    for source in case.glob("log.*"):
        source.rename(logs / source.name)
    control = case / "system/controlDict"
    text = control.read_text()
    controls = [("startFrom", "latestTime"), ("stopAt", "endTime")]
    for key, value in controls:
        text, count = re.subn(rf"(?m)^({key}\s+)[^;\n]+\s*;", rf"\g<1>{value};", text)
        if count != 1:
            raise ResumeError(f"Expected one {key} setting in frozen solver controls")
    # The same lines as the continuation's record, frames included.
    text = continued_controls(text, end_time=end_time, write_interval=write_interval, start_time=checkpoint["time"])
    for key, value in (("endTime", end_time), ("writeInterval", write_interval)):
        if value is not None:
            controls.append((key, re.search(rf"(?m)^{key}\s+([^;\n]+?)\s*;", text)[1]))
    control.write_text(text)
    clipped = []
    for path in (case / "postProcessing").rglob("*.dat"):
        # This is a new copy. Preserve the complete raw histories in the source
        # version and carry only rows at/before the restart into the new branch.
        temporary = path.with_name(path.name + ".continuing")
        omitted = 0
        with path.open("rb") as incoming, temporary.open("xb") as outgoing:
            for line in incoming:
                tokens = line.split(None, 1)
                try:
                    value = float(tokens[0]) if tokens else None
                except ValueError:
                    value = None
                if (
                    value is not None
                    and math.isfinite(value)
                    and value > checkpoint["time"]
                ):
                    omitted += 1
                else:
                    outgoing.write(line)
        temporary.replace(path)
        if omitted:
            clipped.append(
                {
                    "path": path.relative_to(case).as_posix(),
                    "omitted_later_rows": omitted,
                }
            )
    return {
        "start_from": "latestTime",
        "checkpoint_time": checkpoint["time"],
        "controls": dict(controls),
        "history_rows_after_checkpoint_not_used": clipped,
        "later_field_writes_not_used": checkpoint["quarantine"],
    }
