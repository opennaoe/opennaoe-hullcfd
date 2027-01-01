# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Safe, audited cleanup of an OpenFOAM case directory before a re-solve.

The command is **dry-run by default**: it prints exactly what it would
delete, archive, or keep, and touches nothing unless ``--yes`` is given.

The plan is built as an explicit DELETE/ARCHIVE list — never as the inverse of
a keep-list — so anything not matched by a rule is left alone *by construction*.

Rules (case root unless noted):
- time directories ``^[0-9]+(\\.[0-9]+)?$`` with value > 0  -> delete
  (``0`` and ``0.orig`` are kept: ``0`` has value 0 — a fresh-solve IC —;
  ``0.orig`` doesn't match the regex)
- ``processor*/`` subdirs matching the same regex with value > 0 -> delete
  (``processor*/0`` and ``processor*/constant`` are kept)
- ``dynamicCode/``  -> delete   (a stale ``.so`` silently reloads old source)
- ``VTK/``          -> delete   (regenerable, potentially large)
- ``postProcessing/`` -> archive (moved into ``preclean_<ts>/``); ``--no-archive``
  deletes it instead
- ``log.*`` files at the case root -> archive (same rule)

``preclean_*`` archive directories are NEVER matched by any rule — running
clean_case twice never touches a previous archive.

Archives live on the same (scratch) filesystem as the case — a safety net at
clean time, NOT long-term storage. Preserve results to ``$HOME`` before cleaning.

CLI::

    python -m shipcfd.clean_case <case_dir> [--yes] [--no-archive]
"""

from __future__ import annotations

from shipcfd import command_name

import argparse
import logging
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# A time-directory name: an integer or decimal, e.g. "0", "60", "3.5", "4000".
# "0.orig" does NOT match (trailing letters), so it is never a delete target.
_TIME_DIR_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

# Printed in BOTH dry-run and execute modes — clock-hygiene is load-bearing.
ACTIVE_JOB_BANNER = (
    "Never run on a case with an active SLURM job — the solver holds "
    "log/postProcessing files open."
)

# Fixed subdirectories every OpenFOAM case must keep.
_KEEP_TOP = frozenset({"system", "constant", "0", "0.orig"})
_KEEP_PROCESSOR_SUB = frozenset({"0", "constant"})

# Prefix of the archive directories this tool creates; kept, never re-processed.
_ARCHIVE_PREFIX = "preclean_"

# Marker written by scripts/run_solve_time_accurate.sh once it has initialised
# the fields in processor*/0. clean_case keeps processor*/0, so the marker stays
# true and is kept; run_case --force removes processor*/ and removes it too.
INIT_MARKER = ".shipcfd_initialised"

# Record of the serial global copy of an accepted parallel mesh, written after
# mesh acceptance by the generated Allreconstruct or the native GUI runtime:
# "succeeded" or "failed". Allsolve checks it before reconstructPar. It
# describes the mesh, which clean_case keeps, so it is kept; run_case --force
# and Allmesh remove it with the mesh.
MESH_RECONSTRUCTION_RECORD = ".shipcfd_mesh_reconstruction"


class CleanCaseError(Exception):
    """Raised when ``case_dir`` is not a plausible OpenFOAM case."""


@dataclass(frozen=True)
class Action:
    """One planned operation on a path.

    Attributes
    ----------
    path
        Absolute path the operation applies to.
    op
        ``"delete"`` or ``"archive"``.
    reason
        Short human-readable justification (shown in the plan).
    """

    path: Path
    op: str
    reason: str


@dataclass
class CleanPlan:
    """The full audited plan for one case directory.

    Attributes
    ----------
    case_dir
        The case directory the plan applies to.
    actions
        Ordered DELETE/ARCHIVE operations.
    archive_dir
        Destination for archived paths (``case_dir/preclean_<ts>/``), or
        ``None`` when nothing is archived (no ``postProcessing``/``log.*``, or
        ``--no-archive``).
    kept
        ``(path, reason)`` pairs for notable survivors, for the report only.
    """

    case_dir: Path
    actions: list[Action] = field(default_factory=list)
    archive_dir: Path | None = None
    kept: list[tuple[Path, str]] = field(default_factory=list)


def _is_positive_time_name(name: str) -> bool:
    """Return True if ``name`` is a time-dir name with value strictly > 0.

    Parameters
    ----------
    name
        A directory basename.

    Returns
    -------
    bool
        True for e.g. ``"60"``, ``"3.5"``; False for ``"0"``, ``"0.orig"``,
        ``"constant"``.
    """
    if not _TIME_DIR_RE.match(name):
        return False
    try:
        return float(name) > 0.0
    except ValueError:  # pragma: no cover - regex already guarantees a float
        return False


def _resolve_archive_dir(case_dir: Path, timestamp: str) -> Path:
    """Return a non-existing ``preclean_<timestamp>`` dir, suffixing _2, _3, …

    A second clean within the same clock second (or a leftover archive of the
    same name) must not collide with or overwrite an earlier archive.
    """
    candidate = case_dir / f"{_ARCHIVE_PREFIX}{timestamp}"
    i = 2
    while candidate.exists():
        candidate = case_dir / f"{_ARCHIVE_PREFIX}{timestamp}_{i}"
        i += 1
    return candidate


def build_plan(
    case_dir: Path | str,
    *,
    archive: bool = True,
    timestamp: str | None = None,
) -> CleanPlan:
    """Build the DELETE/ARCHIVE plan for ``case_dir`` without touching anything.

    Parameters
    ----------
    case_dir
        The case directory. Must be an explicit path (the CLI never defaults to
        the CWD) and must look like an OpenFOAM case: both ``system/controlDict``
        and ``constant/`` must exist.
    archive
        When True (default), ``postProcessing/`` and ``log.*`` are archived into
        ``case_dir/preclean_<timestamp>/``; when False they are deleted.
    timestamp
        Archive-dir timestamp (``YYYYmmdd_HHMMSS``). Defaults to now; injectable
        for deterministic tests.

    Returns
    -------
    CleanPlan

    Raises
    ------
    CleanCaseError
        If ``case_dir`` is missing/not a directory, or ``system/controlDict`` or
        ``constant/`` is absent.
    """
    case_dir = Path(case_dir)
    if not case_dir.is_dir():
        raise CleanCaseError(f"not a directory: {case_dir}")
    if not (case_dir / "system" / "controlDict").is_file():
        raise CleanCaseError(
            f"{case_dir}: system/controlDict not found — refusing to clean a "
            f"directory that is not an OpenFOAM case."
        )
    if not (case_dir / "constant").is_dir():
        raise CleanCaseError(
            f"{case_dir}: constant/ not found — refusing to clean a directory "
            f"that is not an OpenFOAM case."
        )

    if timestamp is None:
        timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")

    plan = CleanPlan(case_dir=case_dir)
    archives: list[Action] = []

    for entry in sorted(case_dir.iterdir(), key=lambda p: p.name):
        name = entry.name

        if entry.is_dir():
            if name.startswith(_ARCHIVE_PREFIX):
                # Never re-process a prior archive (idempotence).
                plan.kept.append((entry, "prior archive"))
            elif name in _KEEP_TOP:
                plan.kept.append((entry, "required case dir"))
            elif _is_positive_time_name(name):
                plan.actions.append(
                    Action(entry, "delete", "time directory > 0 (stale field)")
                )
            elif name.startswith("processor"):
                _plan_processor(entry, plan)
            elif name == "dynamicCode":
                plan.actions.append(
                    Action(entry, "delete", "stale coded-fvOptions .so hazard")
                )
            elif name == "VTK":
                plan.actions.append(Action(entry, "delete", "regenerable VTK output"))
            elif name == "postProcessing":
                if archive:
                    archives.append(Action(entry, "archive", "force/motion history"))
                else:
                    plan.actions.append(
                        Action(entry, "delete", "force/motion history (--no-archive)")
                    )
            else:
                plan.kept.append((entry, "unmatched — left alone"))
        else:  # a file
            if name.startswith("log."):
                if archive:
                    archives.append(Action(entry, "archive", "solver/slurm log"))
                else:
                    plan.actions.append(
                        Action(entry, "delete", "solver/slurm log (--no-archive)")
                    )
            elif name == INIT_MARKER:
                plan.kept.append((entry, "initialisation marker (processor*/0 kept)"))
            elif name == MESH_RECONSTRUCTION_RECORD:
                plan.kept.append((entry, "mesh reconstruction record (mesh kept)"))
            else:
                plan.kept.append((entry, "unmatched — left alone"))

    # Archive actions ordered after deletes; only claim (and collision-resolve)
    # an archive dir if something is actually archived.
    plan.actions.extend(archives)
    plan.archive_dir = _resolve_archive_dir(case_dir, timestamp) if archives else None
    return plan


def _plan_processor(proc_dir: Path, plan: CleanPlan) -> None:
    """Append delete/keep decisions for one ``processorN/`` subtree to ``plan``."""
    for sub in sorted(proc_dir.iterdir(), key=lambda p: p.name):
        if sub.is_dir() and _is_positive_time_name(sub.name):
            plan.actions.append(
                Action(sub, "delete", "decomposed time > 0 (stale field)")
            )
        elif sub.name in _KEEP_PROCESSOR_SUB:
            plan.kept.append((sub, "decomposition IC/mesh"))
        else:
            plan.kept.append((sub, "unmatched — left alone"))


def format_plan(plan: CleanPlan, *, dry_run: bool) -> str:
    """Render ``plan`` as the human-readable action report (returned, not printed).

    Parameters
    ----------
    plan
        The plan from :func:`build_plan`.
    dry_run
        Whether this is a preview (``True``) or an executed run (``False``);
        only affects the header wording.

    Returns
    -------
    str
    """
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append(f"!! {ACTIVE_JOB_BANNER}")
    lines.append("=" * 72)
    header = "DRY-RUN — no changes will be made" if dry_run else "EXECUTING"
    lines.append(f"clean_case {header}: {plan.case_dir}")
    if plan.archive_dir is not None:
        lines.append(f"archive dir: {plan.archive_dir}")
    lines.append("")

    deletes = [a for a in plan.actions if a.op == "delete"]
    archives = [a for a in plan.actions if a.op == "archive"]
    for a in deletes:
        lines.append(f"  DELETE   {a.path}   ({a.reason})")
    for a in archives:
        lines.append(f"  ARCHIVE  {a.path}   ({a.reason})")
    for path, reason in plan.kept:
        lines.append(f"  keep     {path}   ({reason})")
    lines.append("")
    lines.append(
        f"summary: {len(deletes)} delete, {len(archives)} archive, "
        f"{len(plan.kept)} keep"
    )
    return "\n".join(lines)


def execute_plan(plan: CleanPlan) -> None:
    """Carry out ``plan`` (archive moves first, then deletes). Logs every op.

    Archive moves use :func:`shutil.move`; on the same filesystem (scratch) this
    is an instant rename. Deletes remove directories recursively and files
    directly.

    Parameters
    ----------
    plan
        The plan from :func:`build_plan`.
    """
    archives = [a for a in plan.actions if a.op == "archive"]
    if archives and plan.archive_dir is not None:
        plan.archive_dir.mkdir(exist_ok=False)
        logger.info("created archive dir %s", plan.archive_dir)
        for a in archives:
            dest = plan.archive_dir / a.path.name
            shutil.move(str(a.path), str(dest))
            logger.info("archived %s -> %s", a.path, dest)

    for a in plan.actions:
        if a.op != "delete":
            continue
        if a.path.is_dir():
            shutil.rmtree(a.path)
        else:
            a.path.unlink()
        logger.info("deleted %s", a.path)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=command_name("clean_case"),
        description=(
            "Safe, audited cleanup of an OpenFOAM case before a re-solve. "
            "DRY-RUN by default — prints the plan and changes nothing unless "
            "--yes is given."
        ),
        epilog=(
            "Archives (postProcessing/ and log.* moved into preclean_<ts>/) live "
            "on the same (scratch) filesystem — a safety net at clean time, NOT "
            "long-term storage. Preserve results to $HOME first "
            "before cleaning."
        ),
    )
    p.add_argument("case_dir", help="Case directory (explicit path; never the CWD)")
    p.add_argument(
        "--yes",
        action="store_true",
        help="Actually perform the plan (default is dry-run).",
    )
    p.add_argument(
        "--no-archive",
        action="store_true",
        help="Delete postProcessing/ and log.* instead of archiving them.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        plan = build_plan(args.case_dir, archive=not args.no_archive)
    except CleanCaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    dry_run = not args.yes
    print(format_plan(plan, dry_run=dry_run))
    if dry_run:
        print("\nDRY-RUN: nothing changed. Re-run with --yes to execute.")
        return 0

    execute_plan(plan)
    print("\nclean_case: done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
